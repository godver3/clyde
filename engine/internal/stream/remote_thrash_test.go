package stream

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/nntp"
)

// Found live (2026-12-13): a media server played a 14 GB debrid MKV while it
// also extracted the file's embedded subtitle track, several readers on one
// file at once. The engine ran ~11 cores, its heap went past the soft
// memory limit, and reads timed out. These tests put several sequential
// readers on one remote file and measure what the engine downloads and
// allocates to serve them.

// lazyByte is the content of a virtual file at offset o.
func lazyByte(o int64) byte { return byte(o*131 + o>>17) }

// lazyRanges serves a virtual file of the given size without holding it,
// at bps bytes/s per response (0 = unthrottled), counting requests and
// bytes sent.
type lazyRanges struct {
	size     int64
	bps      int
	requests atomic.Int64
	served   atomic.Int64
}

func (l *lazyRanges) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	l.requests.Add(1)
	var a, b int64 = 0, l.size - 1
	spec := strings.TrimPrefix(r.Header.Get("Range"), "bytes=")
	if parts := strings.SplitN(spec, "-", 2); len(parts) == 2 {
		fmt.Sscan(parts[0], &a)
		if parts[1] != "" {
			fmt.Sscan(parts[1], &b)
		}
	}
	b = min(b, l.size-1)
	w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", a, b, l.size))
	w.Header().Set("Content-Length", fmt.Sprint(b-a+1))
	w.WriteHeader(http.StatusPartialContent)
	const step = 64 << 10
	buf := make([]byte, step)
	for o := a; o <= b; o += step {
		n := min(int64(step), b-o+1)
		for i := int64(0); i < n; i++ {
			buf[i] = lazyByte(o + i)
		}
		if _, err := w.Write(buf[:n]); err != nil {
			return
		}
		l.served.Add(n)
		if l.bps > 0 {
			w.(http.Flusher).Flush()
			time.Sleep(time.Duration(float64(n) / float64(l.bps) * float64(time.Second)))
		}
	}
}

type thrashResult struct {
	read, served, requests int64
	totalAlloc, peakHeap   uint64
	readErrs               int64
	elapsed                time.Duration
}

// runReaders opens one remote file with usul's settings (8 MiB chunks, 4
// connections, 32 MiB read-ahead) and runs `readers` sequential readers
// on it at once, each reading `each` bytes in 128 KiB reads from its own
// start offset.
func runReaders(t *testing.T, readers int, each int64, bps int) thrashResult {
	t.Helper()
	const size = 2 << 30
	srv := &lazyRanges{size: size, bps: bps}
	cdn := httptest.NewServer(srv)
	defer cdn.Close()
	link := optLink{staticLink(cdn.URL), RemoteOptions{ChunkBytes: 8 << 20, MaxConns: 4, ReadAheadBytes: 32 << 20}}
	r := OpenRemote(link, nil, NewCache(256<<20), "thrash", size, ReadAhead{Bytes: 16 << 20})

	runtime.GC()
	var before runtime.MemStats
	runtime.ReadMemStats(&before)
	var peak atomic.Uint64
	stop := make(chan struct{})
	var sampler sync.WaitGroup
	sampler.Add(1)
	go func() {
		defer sampler.Done()
		var m runtime.MemStats
		for {
			select {
			case <-stop:
				return
			case <-time.After(20 * time.Millisecond):
			}
			runtime.ReadMemStats(&m)
			if m.HeapInuse > peak.Load() {
				peak.Store(m.HeapInuse)
			}
		}
	}()

	var read, errs atomic.Int64
	began := time.Now()
	var wg sync.WaitGroup
	for k := 0; k < readers; k++ {
		wg.Add(1)
		go func(k int) {
			defer wg.Done()
			// Spread the readers over the file, like extractors and a player
			// each at their own position.
			start := int64(k) * (size / int64(readers+1))
			buf := make([]byte, 128<<10)
			ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
			defer cancel()
			for off := start; off < start+each; {
				n, err := r.ReadAtCtx(ctx, nntp.Live, buf, off)
				for i := 0; i < n; i++ {
					if buf[i] != lazyByte(off+int64(i)) {
						t.Errorf("reader %d: wrong byte at %d", k, off+int64(i))
						return
					}
				}
				read.Add(int64(n))
				off += int64(n)
				if err != nil && err != io.EOF {
					errs.Add(1)
					return
				}
			}
		}(k)
	}
	wg.Wait()
	elapsed := time.Since(began)
	close(stop)
	sampler.Wait()
	var after runtime.MemStats
	runtime.ReadMemStats(&after)
	return thrashResult{
		read: read.Load(), served: srv.served.Load(), requests: srv.requests.Load(),
		totalAlloc: after.TotalAlloc - before.TotalAlloc, peakHeap: peak.Load(),
		readErrs: errs.Load(), elapsed: elapsed,
	}
}

func (x thrashResult) String() string {
	return fmt.Sprintf("read %d MiB, served %d MiB (%.2fx), %d requests, alloc %d MiB, peak heap %d MiB, %d read errors, %s",
		x.read>>20, x.served>>20, float64(x.served)/float64(max(x.read, 1)), x.requests,
		x.totalAlloc>>20, x.peakHeap>>20, x.readErrs, x.elapsed.Round(time.Millisecond))
}

// More readers than maxStreams on one file must share it, not take turns
// retiring each other's streams: the bytes downloaded stay close to the
// bytes read, and nobody times out.
func TestRemoteManyReadersShareOneFile(t *testing.T) {
	for _, readers := range []int{1, 3, 4, 6} {
		res := runReaders(t, readers, 64<<20, 50<<20)
		t.Logf("%d readers: %s", readers, res)
		if res.readErrs > 0 || res.read != int64(readers)*(64<<20) {
			t.Fatalf("%d readers: reads failed: %s", readers, res)
		}
		if res.served > res.read*3/2 {
			t.Fatalf("%d readers: downloaded %.1fx the bytes read: %s", readers, float64(res.served)/float64(res.read), res)
		}
		if res.requests > int64(20*readers) {
			t.Fatalf("%d readers: %d requests: %s", readers, res.requests, res)
		}
		if res.elapsed > 20*time.Second {
			t.Fatalf("%d readers: took %s: %s", readers, res.elapsed, res)
		}
	}
}
