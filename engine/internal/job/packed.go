package job

import (
	"container/list"
	"context"
	"fmt"
	"io"
	"sync"

	"github.com/godver3/cli_debrid/engine/internal/archive"
	"github.com/godver3/cli_debrid/engine/internal/nntp"
)

// Packed names a compressed archive member. Only music jobs have them
// (Options.Packed): their files are small, so decoding one from its start
// costs a second or two. Video stays as it was: stored members only.
type Packed struct {
	Kind     string `json:"kind"`   // archive.PackedRAR, Packed7z or PackedZip
	Member   string `json:"member"` // path inside the archive
	Password string `json:"password,omitempty"`
}

// PackedMemoryLimit bounds the decoded bytes kept for all open jobs.
// Members not being read are dropped first, least recently used first.
var PackedMemoryLimit int64 = 1 << 30

// packedMember is a member's decoded bytes so far, shared by every reader
// of it in one job. Reads past what is decoded decode further, in order;
// earlier bytes come from memory, so seeking back is free.
type packedMember struct {
	fs   *Files
	e    Entry
	key  string
	mu   sync.Mutex
	data []byte
	rc   io.ReadCloser
	ctx  *ctxReader // the reads the decoder makes use the current caller's context
	done bool
	err  error
	elem *list.Element // in packedLRU
}

var (
	packedMu    sync.Mutex
	packedLRU   = list.New() // *packedMember, most recently used at the front
	packedBytes int64
)

func (fs *Files) packedEntry(e Entry) *packedMember {
	key := e.Packed.Kind + "\x00" + e.Packed.Member + "\x00" + e.FromArchive
	fs.packedMu.Lock()
	defer fs.packedMu.Unlock()
	if fs.packed == nil {
		fs.packed = map[string]*packedMember{}
	}
	if m := fs.packed[key]; m != nil {
		return m
	}
	m := &packedMember{fs: fs, e: e, key: key}
	fs.packed[key] = m
	return m
}

func (m *packedMember) readAt(ctx context.Context, prio nntp.Priority, p []byte, off int64) (int, error) {
	if off >= m.e.Size {
		return 0, io.EOF
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	want := min(off+int64(len(p)), m.e.Size)
	if int64(len(m.data)) < want && !m.done {
		if err := m.decode(ctx, prio, want); err != nil && int64(len(m.data)) <= off {
			return 0, err
		}
	}
	touch(m)
	if off >= int64(len(m.data)) {
		if m.err != nil {
			return 0, m.err
		}
		return 0, io.EOF
	}
	n := copy(p, m.data[off:])
	if n < len(p) {
		return n, io.EOF
	}
	return n, nil
}

// decode extends data to at least want bytes (or the member's end).
func (m *packedMember) decode(ctx context.Context, prio nntp.Priority, want int64) error {
	if m.err != nil {
		return m.err
	}
	if m.rc == nil {
		m.ctx = &ctxReader{}
		m.ctx.set(ctx, prio)
		vols := make([]archive.Volume, len(m.e.Pieces))
		for i, pc := range m.e.Pieces {
			if pc.Source < 0 || pc.Source >= len(m.fs.sources) {
				m.err = fmt.Errorf("job: %s: volume %d has no source", m.e.Name, i+1)
				return m.err
			}
			vols[i] = archive.Volume{Name: fmt.Sprintf("vol%04d", i+1), R: m.ctx.wrap(m.fs.sources[pc.Source]), Size: pc.Length, ID: i}
		}
		rc, err := archive.OpenPacked(m.e.Packed.Kind, vols, m.e.Packed.Member, m.e.Packed.Password)
		if err != nil {
			m.err = fmt.Errorf("job: %s: %w", m.e.Name, err)
			return m.err
		}
		m.rc = rc
	}
	m.ctx.set(ctx, prio)
	before := int64(len(m.data))
	buf := make([]byte, 1<<20)
	for int64(len(m.data)) < want {
		n, err := io.ReadFull(m.rc, buf[:min(int64(len(buf)), m.e.Size-int64(len(m.data)))])
		m.data = append(m.data, buf[:n]...)
		if err == io.EOF || err == io.ErrUnexpectedEOF || int64(len(m.data)) >= m.e.Size {
			m.finish()
			if int64(len(m.data)) < m.e.Size {
				m.err = fmt.Errorf("job: %s: archive ended after %d of %d bytes", m.e.Name, len(m.data), m.e.Size)
			}
			break
		}
		if err != nil {
			// A failed read (network, a missing article) leaves the
			// decoder unusable: the next read starts over from the top.
			m.rc.Close()
			m.rc = nil
			m.data = m.data[:0]
			account(m, -before)
			return fmt.Errorf("job: %s: %w", m.e.Name, err)
		}
	}
	account(m, int64(len(m.data))-before)
	return m.err
}

func (m *packedMember) finish() {
	m.done = true
	if m.rc != nil {
		m.rc.Close()
		m.rc = nil
	}
}

// drop frees the decoded bytes (m.mu held by the caller, or m unused).
func (m *packedMember) drop() {
	if m.rc != nil {
		m.rc.Close()
		m.rc = nil
	}
	m.data, m.done, m.err = nil, false, nil
}

func touch(m *packedMember) {
	packedMu.Lock()
	if m.elem != nil {
		packedLRU.MoveToFront(m.elem)
	}
	packedMu.Unlock()
}

// account adds n decoded bytes for m, then drops other members (least
// recently used, not being read) while over PackedMemoryLimit.
func account(m *packedMember, n int64) {
	packedMu.Lock()
	if m.elem == nil {
		m.elem = packedLRU.PushFront(m)
	}
	packedBytes += n
	var victims []*packedMember
	for e := packedLRU.Back(); e != nil && packedBytes > PackedMemoryLimit; {
		prev := e.Prev()
		if v := e.Value.(*packedMember); v != m && v.mu.TryLock() {
			packedBytes -= int64(len(v.data))
			packedLRU.Remove(e)
			v.elem = nil
			victims = append(victims, v)
		}
		e = prev
	}
	packedMu.Unlock()
	for _, v := range victims {
		v.drop()
		v.mu.Unlock()
	}
}

// release frees every decoded member of fs (its job was closed).
func (fs *Files) release() {
	fs.packedMu.Lock()
	ms := fs.packed
	fs.packed = nil
	fs.packedMu.Unlock()
	for _, m := range ms {
		m.mu.Lock()
		packedMu.Lock()
		if m.elem != nil {
			packedBytes -= int64(len(m.data))
			packedLRU.Remove(m.elem)
			m.elem = nil
		}
		packedMu.Unlock()
		m.drop()
		m.mu.Unlock()
	}
}

// Close frees what fs holds in memory (decoded packed members).
func (fs *Files) Close() { fs.release() }

// ctxReader passes the context of the read that drives the decoder to the
// volume reads it makes (the decoder's own API has no context).
type ctxReader struct {
	mu   sync.Mutex
	ctx  context.Context
	prio nntp.Priority
}

func (c *ctxReader) set(ctx context.Context, prio nntp.Priority) {
	c.mu.Lock()
	c.ctx, c.prio = ctx, prio
	c.mu.Unlock()
}

func (c *ctxReader) wrap(src sourceReader) io.ReaderAt { return ctxReaderAt{c, src} }

type ctxReaderAt struct {
	c   *ctxReader
	src sourceReader
}

func (r ctxReaderAt) ReadAt(p []byte, off int64) (int, error) {
	r.c.mu.Lock()
	ctx, prio := r.c.ctx, r.c.prio
	r.c.mu.Unlock()
	return r.src.ReadAtCtx(ctx, prio, p, off)
}
