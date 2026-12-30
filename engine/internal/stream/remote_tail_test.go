package stream

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/nntp"
)

// genRanges serves a virtual file of size bytes (byte at i = i%251) with
// RD-style range handling: an end past EOF is clamped to size-1.
func genRanges(size int64, reqs *atomic.Int64, latency time.Duration) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if reqs != nil {
			reqs.Add(1)
		}
		time.Sleep(latency)
		var a, b int64 = 0, size - 1
		spec := strings.TrimPrefix(r.Header.Get("Range"), "bytes=")
		if parts := strings.SplitN(spec, "-", 2); len(parts) == 2 {
			fmt.Sscan(parts[0], &a)
			if parts[1] != "" {
				fmt.Sscan(parts[1], &b)
			}
		}
		if b > size-1 {
			b = size - 1
		}
		if a > b {
			w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
			return
		}
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", a, b, size))
		w.Header().Set("Content-Length", fmt.Sprint(b-a+1))
		w.WriteHeader(http.StatusPartialContent)
		buf := make([]byte, 32<<10)
		for p := a; p <= b; {
			n := min(int64(len(buf)), b-p+1)
			for i := range n {
				buf[i] = byte((p + i) % 251)
			}
			if _, err := w.Write(buf[:n]); err != nil {
				return
			}
			p += n
		}
	}
}

// Found live 2026-11-30: a Plex scan hung ~2 min per file on reads of a
// file's last bytes ("read failed ... context deadline exceeded") while RD
// served the same range in 0.6 s. A stream started mid-chunk ends at EOF
// with a partial chunk that was never cached; its buffers were dropped
// before the waiting read copied them, so the read started the same
// download again, dozens of times. Sizes and offsets are the live ones;
// one read of the tail must make one request.
func TestTailReadPastEOF(t *testing.T) {
	cases := []struct {
		name      string
		size, off int64
		n         int
	}{
		{"1191 live", 668506011, 668438528, 69632},
		{"1179 live a", 702754985, 702689280, 69632},
		{"1179 live b", 702754985, 702693376, 4096},
		{"1190 ok", 531719659, 531719659 - 69632, 69632},
		{"1192", 601585824, 601489408, 131072},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var reqs atomic.Int64
			cdn := httptest.NewServer(genRanges(c.size, &reqs, 50*time.Millisecond))
			defer cdn.Close()
			r := OpenRemote(staticLink(cdn.URL), nil, NewCache(64<<20), "TAIL"+c.name, c.size, ReadAhead{Bytes: 16 << 20})
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			buf := make([]byte, c.n)
			start := time.Now()
			n, err := r.ReadAtCtx(ctx, nntp.Live, buf, c.off)
			want := min(int64(c.n), c.size-c.off)
			t.Logf("requests=%d chunk=%d lastChunkLen=%d off-in-chunk=%d n=%d err=%v took=%s",
				reqs.Load(), r.chunkSize, r.chunkLen(int((c.size-1)/r.chunkSize)), c.off%r.chunkSize, n, err, time.Since(start))
			if reqs.Load() > 1 {
				t.Errorf("one tail read made %d requests: the stream re-downloaded the tail", reqs.Load())
			}
			if int64(n) != want {
				t.Fatalf("n=%d want %d err=%v", n, want, err)
			}
			for i := range n {
				if buf[i] != byte((c.off+int64(i))%251) {
					t.Fatalf("byte %d differs", i)
				}
			}
		})
	}
}
