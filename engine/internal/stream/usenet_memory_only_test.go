package stream

import (
	"context"
	"sync"
	"testing"

	"github.com/godver3/cli_debrid/engine/internal/nntp"
)

// recordingTier is a disk tier that records which keys it was asked for.
type recordingTier struct {
	mu   sync.Mutex
	data map[string][]byte
	gets []string
	puts []string
}

func newRecordingTier() *recordingTier { return &recordingTier{data: map[string][]byte{}} }

func (t *recordingTier) Get(key string) ([]byte, bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.gets = append(t.gets, key)
	d, ok := t.data[key]
	return d, ok
}

func (t *recordingTier) Put(key string, data []byte) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.puts = append(t.puts, key)
	t.data[key] = data
}

func fetchBytes(b []byte) func(context.Context) ([]byte, error) {
	return func(context.Context) ([]byte, error) { return b, nil }
}

func TestUsenetMemoryOnlyKeepsSegmentsOffDisk(t *testing.T) {
	disk := newRecordingTier()
	c := NewCache(64 << 20).WithDisk(disk).UsenetMemoryOnly(true)

	if _, err := c.Do("<seg1@example>", nntp.Live, fetchBytes([]byte("usenet"))); err != nil {
		t.Fatal(err)
	}
	c.Put("<seg2@example>", []byte("usenet"))
	c.Put("remote:abc:0", []byte("debrid"))
	if _, err := c.Do("remote:abc:1", nntp.Live, fetchBytes([]byte("debrid"))); err != nil {
		t.Fatal(err)
	}

	disk.mu.Lock()
	defer disk.mu.Unlock()
	for _, k := range append(append([]string{}, disk.gets...), disk.puts...) {
		if hedgeable(k) {
			t.Fatalf("usenet key %q reached the disk tier", k)
		}
	}
	if len(disk.puts) != 2 {
		t.Fatalf("debrid data should still be written to disk: puts=%v", disk.puts)
	}
}

func TestUsenetOnDiskByDefault(t *testing.T) {
	disk := newRecordingTier()
	c := NewCache(64 << 20).WithDisk(disk)
	if _, err := c.Do("<seg1@example>", nntp.Live, fetchBytes([]byte("usenet"))); err != nil {
		t.Fatal(err)
	}
	disk.mu.Lock()
	defer disk.mu.Unlock()
	if len(disk.puts) != 1 || disk.puts[0] != "<seg1@example>" {
		t.Fatalf("without the option usenet segments go to disk as before: puts=%v", disk.puts)
	}
}
