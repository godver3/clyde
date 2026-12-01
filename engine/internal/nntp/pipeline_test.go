package nntp

import (
	"bufio"
	"bytes"
	"context"
	"io"
	"net"
	"sync"
	"testing"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/nntptest"
)

func pipelined(srv *nntptest.Server, name string, conns, depth int) Provider {
	p := provider(srv, name, conns)
	p.Pipeline = depth
	return p
}

// fetchStaggered starts one read per article, a little apart so each sees
// the connections the earlier ones took, and returns their results.
func fetchStaggered(t *testing.T, c *Client, prio Priority, arts []nntptest.Article) [][]byte {
	t.Helper()
	out := make([][]byte, len(arts))
	errs := make([]error, len(arts))
	var wg sync.WaitGroup
	for i, a := range arts {
		wg.Add(1)
		go func(i int, id string) {
			defer wg.Done()
			out[i], _, errs[i] = c.Body(context.Background(), prio, id)
		}(i, a.ID)
		time.Sleep(10 * time.Millisecond)
	}
	wg.Wait()
	for i, err := range errs {
		if err != nil {
			t.Fatalf("article %d: %v", i, err)
		}
	}
	return out
}

// With Pipeline 2, four overlapping read-ahead fetches share two
// connections (each carries two), and every article decodes to its own
// bytes.
func TestPipelinedReadAheadSharesConnections(t *testing.T) {
	data := awkward(4 * 3000)
	arts := nntptest.Post("pipe", "pipe.bin", data, 3000)
	srv := nntptest.Start(t, arts...)
	srv.SetDelay(150 * time.Millisecond)
	c, _ := NewClient([]Provider{pipelined(srv, "a", 8, 2)})
	defer c.Close()
	got := fetchStaggered(t, c, Prefetch, arts)
	for i := range arts {
		if !bytes.Equal(got[i], data[i*3000:(i+1)*3000]) {
			t.Fatalf("article %d has the wrong bytes", i)
		}
	}
	if n := srv.Accepts.Load(); n != 2 {
		t.Fatalf("%d connections opened, want 2", n)
	}
}

// Off (the default), the same fetches each take their own connection.
func TestPipelineOffUsesOneConnectionPerFetch(t *testing.T) {
	arts := nntptest.Post("nopipe", "nopipe.bin", awkward(4*3000), 3000)
	srv := nntptest.Start(t, arts...)
	srv.SetDelay(150 * time.Millisecond)
	c, _ := NewClient([]Provider{provider(srv, "a", 8)})
	defer c.Close()
	fetchStaggered(t, c, Prefetch, arts)
	if n := srv.Accepts.Load(); n != 4 {
		t.Fatalf("%d connections opened, want 4", n)
	}
}

// Playback never queues behind read-ahead: a live read opens its own
// connection even when a read-ahead one has room.
func TestLiveReadNeverSharesAConnection(t *testing.T) {
	arts := nntptest.Post("live", "live.bin", awkward(2*3000), 3000)
	srv := nntptest.Start(t, arts...)
	srv.SetDelay(150 * time.Millisecond)
	c, _ := NewClient([]Provider{pipelined(srv, "a", 8, 4)})
	defer c.Close()
	done := make(chan error, 1)
	go func() {
		_, _, err := c.Body(context.Background(), Prefetch, arts[0].ID)
		done <- err
	}()
	time.Sleep(20 * time.Millisecond)
	if _, _, err := c.Body(context.Background(), Live, arts[1].ID); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if n := srv.Accepts.Load(); n != 2 {
		t.Fatalf("%d connections opened, want 2 (live must not share)", n)
	}
}

// A missing article ahead in the queue is a clean answer: the request
// behind it on the same connection still gets its article, and the
// missing one is proof.
func TestPipelinedMissingArticleAheadIsClean(t *testing.T) {
	arts := nntptest.Post("pmiss", "pmiss.bin", awkward(2*3000), 3000)
	srv := nntptest.Start(t, arts...)
	srv.Remove(arts[0].ID)
	srv.SetDelay(100 * time.Millisecond)
	c, _ := NewClient([]Provider{pipelined(srv, "a", 8, 2)})
	defer c.Close()
	var wg sync.WaitGroup
	var err0, err1 error
	wg.Add(2)
	go func() { defer wg.Done(); _, _, err0 = c.Body(context.Background(), Prefetch, arts[0].ID) }()
	time.Sleep(10 * time.Millisecond)
	go func() { defer wg.Done(); _, _, err1 = c.Body(context.Background(), Prefetch, arts[1].ID) }()
	wg.Wait()
	if !IsNotFound(err0) {
		t.Fatalf("missing article: %v", err0)
	}
	if err1 != nil {
		t.Fatalf("article behind it: %v", err1)
	}
	if n := srv.Accepts.Load(); n != 1 {
		t.Fatalf("%d connections opened, want 1", n)
	}
}

// When the server drops the connection while answering the first request,
// the request queued behind it fails over to a fresh connection instead of
// reading a broken stream, and nothing is reported missing.
func TestPipelinedDroppedConnectionRetriesQueuedRequest(t *testing.T) {
	arts := nntptest.Post("pdrop", "pdrop.bin", awkward(2*3000), 3000)
	srv := nntptest.Start(t, arts...)
	srv.Drop(arts[0].ID)
	srv.SetDelay(100 * time.Millisecond)
	c, _ := NewClient([]Provider{pipelined(srv, "a", 8, 2)})
	defer c.Close()
	var wg sync.WaitGroup
	var err0, err1 error
	var got1 []byte
	wg.Add(2)
	go func() { defer wg.Done(); _, _, err0 = c.Body(context.Background(), Prefetch, arts[0].ID) }()
	time.Sleep(10 * time.Millisecond)
	go func() { defer wg.Done(); got1, _, err1 = c.Body(context.Background(), Prefetch, arts[1].ID) }()
	wg.Wait()
	if err0 == nil || IsNotFound(err0) {
		t.Fatalf("dropped article: got %v, want an inconclusive error", err0)
	}
	if err1 != nil || len(got1) != 3000 {
		t.Fatalf("queued article: %v (%d bytes)", err1, len(got1))
	}
}

// A cancelled read-ahead on a shared connection doesn't hang the request
// queued behind it.
func TestPipelinedCancelDoesNotHangQueue(t *testing.T) {
	arts := nntptest.Post("pcancel", "pcancel.bin", awkward(2*3000), 3000)
	srv := nntptest.Start(t, arts...)
	srv.SetDelay(200 * time.Millisecond)
	c, _ := NewClient([]Provider{pipelined(srv, "a", 8, 2)})
	defer c.Close()
	ctx, cancel := context.WithCancel(context.Background())
	first := make(chan error, 1)
	go func() { _, _, err := c.Body(ctx, Prefetch, arts[0].ID); first <- err }()
	time.Sleep(10 * time.Millisecond)
	second := make(chan error, 1)
	go func() { _, _, err := c.Body(context.Background(), Prefetch, arts[1].ID); second <- err }()
	time.Sleep(30 * time.Millisecond)
	cancel()
	<-first
	select {
	case err := <-second:
		if err != nil {
			t.Fatalf("queued request: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("queued request hung after the one ahead was cancelled")
	}
}

// A read-ahead waiter queued for a connection of its own is handed a place
// on the connection as soon as it is shared, and again whenever a request
// on it finishes: two requests overlap instead of taking turns.
func TestQueuedReadAheadIsHandedASharedPlace(t *testing.T) {
	pl := newPool(Provider{Name: "a", MaxConns: 1, Pipeline: 2})
	c := &conn{}
	pl.open = 1 // c is out, the pool is full
	_, _, ok, _, ch := pl.enqueue(Prefetch, true)
	if ok || ch == nil {
		t.Fatal("expected to queue")
	}
	_, _, _, _, live := pl.enqueue(Live, false)
	pl.offer(c)
	select {
	case s := <-ch:
		if s.c != c || !s.ride {
			t.Fatalf("got %+v", s)
		}
	default:
		t.Fatal("queued read-ahead not handed a place when the connection was shared")
	}
	select {
	case <-live:
		t.Fatal("a live waiter was handed a shared place")
	default:
	}
	// The first request finishes: another queued read-ahead takes its place.
	_, _, _, _, ch2 := pl.enqueue(Prefetch, true)
	pl.put(c, false)
	select {
	case s := <-ch2:
		if !s.ride {
			t.Fatal("not a ride")
		}
	default:
		t.Fatal("place freed by a finished request not handed on")
	}
	// An unused place given back, then the last request: the connection
	// goes to the live waiter, whole.
	pl.passOn(&slot{c: c, ride: true})
	pl.put(c, false)
	select {
	case s := <-live:
		if s.c != c || s.ride {
			t.Fatalf("live got %+v", s)
		}
	default:
		t.Fatal("connection not handed to the live waiter once free")
	}
	if c.riders != 0 || len(pl.ridable) != 0 {
		t.Fatalf("riders=%d ridable=%d", c.riders, len(pl.ridable))
	}
}

// Two read-ahead requests started together on one connection both finish
// on it (one rides, whichever way the race goes).
func TestSimultaneousReadAheadShareOneConnection(t *testing.T) {
	arts := nntptest.Post("simul", "simul.bin", awkward(20*3000), 3000)
	srv := nntptest.Start(t, arts...)
	srv.SetDelay(20 * time.Millisecond)
	c, _ := NewClient([]Provider{pipelined(srv, "a", 1, 2)})
	defer c.Close()
	var wg sync.WaitGroup
	for w := range 2 {
		wg.Add(1)
		go func(w int) {
			defer wg.Done()
			for i := w; i < len(arts); i += 2 {
				if _, _, err := c.Body(context.Background(), Prefetch, arts[i].ID); err != nil {
					t.Error(err)
					return
				}
			}
		}(w)
	}
	wg.Wait()
	if n := srv.Accepts.Load(); n != 1 {
		t.Fatalf("%d connections, want 1", n)
	}
}

// Two answers already back to back on the wire (pipelining): decoding the
// first must leave the second whole for the next request. The decoders
// read ahead in chunks; reading the connection directly they swallowed it.
func TestBodyLeavesTheNextAnswerOnTheWire(t *testing.T) {
	data := awkward(2 * 3000)
	arts := nntptest.Post("b2b", "b2b.bin", data, 3000)
	var wire bytes.Buffer
	for _, a := range arts {
		wire.WriteString("222 0 <" + a.ID + ">\r\n")
		wire.Write(a.Body)
	}
	local, remote := net.Pipe()
	defer local.Close()
	go io.Copy(io.Discard, remote) // the commands sent
	c := &conn{nc: local, r: bufio.NewReaderSize(&wire, 64*1024), provider: Provider{Timeout: time.Second}}
	for i, a := range arts {
		got, _, err := c.body(a.ID, nil)
		if err != nil {
			t.Fatalf("article %d: %v", i, err)
		}
		if !bytes.Equal(got, data[i*3000:(i+1)*3000]) {
			t.Fatalf("article %d has the wrong bytes", i)
		}
	}
}

// A read-ahead request queued behind another on a shared connection only
// counts as on the wire (the acquire hook a live read uses to decide
// whether to wait for it) once its own turn starts.
func TestQueuedSharedRequestIsNotOnTheWireUntilItsTurn(t *testing.T) {
	arts := nntptest.Post("turnhook", "turnhook.bin", awkward(2*3000), 3000)
	srv := nntptest.Start(t, arts...)
	srv.SetDelay(200 * time.Millisecond)
	c, _ := NewClient([]Provider{pipelined(srv, "a", 1, 2)})
	defer c.Close()
	start := time.Now()
	var wg sync.WaitGroup
	wg.Add(2)
	go func() { defer wg.Done(); c.Body(context.Background(), Prefetch, arts[0].ID) }()
	time.Sleep(20 * time.Millisecond)
	var hookAt time.Duration
	ctx := WithAcquireHook(context.Background(), func() { hookAt = time.Since(start) })
	go func() { defer wg.Done(); c.Body(ctx, Prefetch, arts[1].ID) }()
	wg.Wait()
	if n := srv.Accepts.Load(); n != 1 {
		t.Fatalf("%d connections, want the second request to share", n)
	}
	if hookAt < 150*time.Millisecond {
		t.Fatalf("queued request reported on the wire after %v, before the one ahead finished", hookAt)
	}
}
