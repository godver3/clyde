package nntp

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/yenc"
)

// Provider is one usenet server account.
type Provider struct {
	Name     string `json:"name"`
	Host     string `json:"host"`
	Port     int    `json:"port"`
	TLS      bool   `json:"tls"`
	Username string `json:"username"`
	Password string `json:"password"`
	// MaxConns caps open connections to this provider.
	MaxConns int `json:"max_conns"`
	// Backup providers are only asked after every primary provider failed
	// to deliver an article (missing or unreachable).
	Backup bool `json:"backup"`
	// TimeoutSeconds bounds dial, each command, and each idle gap while
	// reading a body (default 30). Timeout overrides it (tests).
	TimeoutSeconds int           `json:"timeout_seconds"`
	Timeout        time.Duration `json:"-"`
	// Reserve keeps this many connections for live (playback) reads:
	// prefetch, imports' background work and health checks never take the
	// last Reserve connections. Clamped to MaxConns-1.
	Reserve int `json:"reserve"`
	// MinIdle connections are dialled ahead of time and kept open, so the
	// first read of a session skips the TCP/TLS/AUTH handshake.
	MinIdle int `json:"min_idle"`
	// Backbone names the article store this server shares with others
	// (e.g. "omicron"). When one server of a backbone answers "no such
	// article", the others on it have the same store and are not asked:
	// they count as having answered the same (cli_mount's backbone
	// exclusion). Empty = its own backbone.
	Backbone string `json:"backbone,omitempty"`
	// Pipeline lets up to this many read-ahead requests share one
	// connection: each sends its command while the one before is still
	// arriving, so the connection has no idle round trip between
	// articles. Playback and mount reads never share. 0 or 1 = off.
	Pipeline int `json:"pipeline,omitempty"`
}

func (p Provider) backbone() string { return strings.ToLower(strings.TrimSpace(p.Backbone)) }

func (p Provider) addr() string { return net.JoinHostPort(p.Host, strconv.Itoa(p.Port)) }

func (p Provider) timeout() time.Duration {
	if p.Timeout > 0 {
		return p.Timeout
	}
	if p.TimeoutSeconds > 0 {
		return time.Duration(p.TimeoutSeconds) * time.Second
	}
	return 30 * time.Second
}

// Meta is the yEnc header of one article (one segment of a file).
type Meta struct {
	FileName string
	FileSize int64 // whole file, decoded
	Part     int64
	Total    int64
	Offset   int64 // where this part starts in the file (0-based)
	PartSize int64 // decoded size of this part
}

// conn is one authenticated NNTP connection. Requests on it take turns
// (turn): with pipelining several may be queued, each sending its command
// after the one before and reading its answer after the one before.
type conn struct {
	nc       net.Conn
	r        *bufio.Reader
	provider Provider
	// lastUsed is when the connection was last returned idle (or dialed).
	// Only written while no request holds the connection.
	lastUsed time.Time

	// Pipelining (pool.offer/ride/put): requests sharing the connection
	// and whether one of them broke it. Guarded by the pool's mu.
	riders int
	broken bool
	// tailSent/tailDone: the last queued request's "command sent" and
	// "answer read" signals (closed when done). Guarded by pmu.
	pmu                sync.Mutex
	tailSent, tailDone chan struct{}
}

func dial(ctx context.Context, p Provider) (*conn, error) {
	d := net.Dialer{Timeout: p.timeout()}
	var nc net.Conn
	var err error
	if p.TLS {
		td := tls.Dialer{NetDialer: &d, Config: &tls.Config{ServerName: p.Host}}
		nc, err = td.DialContext(ctx, "tcp", p.addr())
	} else {
		nc, err = d.DialContext(ctx, "tcp", p.addr())
	}
	if err != nil {
		return nil, err
	}
	c := &conn{nc: nc, r: bufio.NewReaderSize(nc, 64*1024), provider: p}
	code, msg, err := c.readStatus()
	if err != nil {
		nc.Close()
		return nil, err
	}
	if code != 200 && code != 201 {
		nc.Close()
		return nil, classifyConnect(code, msg)
	}
	if p.Username != "" {
		if err := c.auth(); err != nil {
			nc.Close()
			return nil, err
		}
	}
	c.lastUsed = time.Now()
	return c, nil
}

func (c *conn) close() { _ = c.nc.Close() }

// abort closes the transport immediately, without a TLS close notification.
func (c *conn) abort() {
	if nc, ok := c.nc.(*tls.Conn); ok {
		_ = nc.NetConn().Close()
		return
	}
	c.close()
}

func (c *conn) deadline() { _ = c.nc.SetDeadline(time.Now().Add(c.provider.timeout())) }

func (c *conn) send(cmd string) error {
	c.deadline()
	_, err := io.WriteString(c.nc, cmd+"\r\n")
	return err
}

func (c *conn) readStatus() (int, string, error) {
	c.deadline()
	line, err := c.r.ReadString('\n')
	if err != nil {
		return 0, "", err
	}
	line = strings.TrimRight(line, "\r\n")
	if len(line) < 3 {
		return 0, "", fmt.Errorf("nntp: short status line %q", line)
	}
	code, err := strconv.Atoi(line[:3])
	if err != nil {
		return 0, "", fmt.Errorf("nntp: bad status line %q", line)
	}
	return code, strings.TrimSpace(line[3:]), nil
}

func (c *conn) auth() error {
	if err := c.send("AUTHINFO USER " + c.provider.Username); err != nil {
		return err
	}
	code, msg, err := c.readStatus()
	if err != nil {
		return err
	}
	if code == 281 {
		return nil
	}
	if code != 381 {
		return classifyConnect(code, msg)
	}
	if err := c.send("AUTHINFO PASS " + c.provider.Password); err != nil {
		return err
	}
	code, msg, err = c.readStatus()
	if err != nil {
		return err
	}
	if code != 281 {
		if code == 400 || busyMsg(msg) {
			return fmt.Errorf("%w: %d %s", ErrBusy, code, msg)
		}
		return fmt.Errorf("%w: %d %s", ErrAuth, code, msg)
	}
	return nil
}

func formatID(id string) string {
	id = strings.TrimSpace(id)
	if !strings.HasPrefix(id, "<") {
		id = "<" + id + ">"
	}
	return id
}

// turn queues cmd on the connection: it is sent once the command before it
// was sent, and turn returns once the answer before it was read, so this
// caller reads its own answer next. finish(clean) must be called exactly
// once after reading; when the answer was not read cleanly the connection
// is aborted first, so a request queued behind fails instead of reading
// the rest of this answer as its own. onTurn (if set) is called once the
// answers before this one have been read: the request is really on the
// wire from then on.
func (c *conn) turn(cmd string, onTurn func()) (finish func(clean bool), err error) {
	c.pmu.Lock()
	prevSent, prevDone := c.tailSent, c.tailDone
	sent, done := make(chan struct{}), make(chan struct{})
	c.tailSent, c.tailDone = sent, done
	c.pmu.Unlock()
	finish = func(clean bool) {
		if !clean {
			c.abort()
		}
		close(done)
	}
	if prevSent != nil {
		<-prevSent
	}
	err = c.send(cmd)
	close(sent)
	if err == nil && prevDone != nil {
		<-prevDone
	}
	if err != nil {
		finish(false)
		return nil, err
	}
	if onTurn != nil {
		onTurn()
	}
	return finish, nil
}

// body fetches and yEnc-decodes one article. On success the connection is
// positioned after the NNTP terminator and can be reused. Any error other
// than a clean status-code answer leaves the connection unusable.
func (c *conn) body(id string, onTurn func()) (_ []byte, _ Meta, err error) {
	finish, err := c.turn("BODY "+formatID(id), onTurn)
	if err != nil {
		return nil, Meta{}, err
	}
	clean := false
	defer func() { finish(clean) }()
	code, msg, err := c.readStatus()
	if err != nil {
		return nil, Meta{}, err
	}
	if code != 222 {
		clean = true
		return nil, Meta{}, classify(code, msg)
	}
	// Both decoder backends consume the raw NNTP stream: they undo
	// dot-stuffing and read through the ".\r\n" terminator themselves.
	dec := yenc.AcquireDecoder(&articleReader{c: c, lineStart: true})
	defer yenc.ReleaseDecoder(dec)
	var out bytes.Buffer
	out.Grow(800 * 1024)
	if _, err := io.Copy(&out, dec); err != nil {
		if yenc.IsTruncated(err) {
			// The whole article (through =yend and the terminator) arrived
			// and decoded short: this server's copy is truncated.
			clean = true
			return nil, Meta{}, fmt.Errorf("nntp: %s: %w: %v", id, ErrTruncated, err)
		}
		return nil, Meta{}, fmt.Errorf("nntp: decode %s: %w", id, err)
	}
	m := dec.Meta
	clean = true
	return out.Bytes(), Meta{
		FileName: m.FileName, FileSize: m.FileSize, Part: m.PartNumber,
		Total: m.TotalParts, Offset: m.Offset, PartSize: m.PartSize,
	}, nil
}

// stat asks whether an article exists without downloading it.
func (c *conn) stat(id string, onTurn func()) (bool, error) {
	finish, err := c.turn("STAT "+formatID(id), onTurn)
	if err != nil {
		return false, err
	}
	code, msg, err := c.readStatus()
	finish(err == nil)
	if err != nil {
		return false, err
	}
	switch code {
	case 223:
		return true, nil
	case 430, 423:
		return false, nil
	}
	return false, classify(code, msg)
}

// articleReader hands the decoder one article's raw body: the bytes up to
// and including the ".\r\n" terminator line, then io.EOF. The decoders
// buffer ahead in chunks; reading the connection directly they would also
// swallow (and drop) the start of the next answer, which with pipelining
// is already arriving. Bytes past the terminator stay in the connection's
// reader for the next request. Every read refreshes the idle deadline, so
// a slow but moving transfer never times out while a stalled one does.
type articleReader struct {
	c         *conn
	pending   []byte // rest of the last line read (into c.r's buffer)
	lineStart bool   // the next byte starts a line
	done      bool   // the terminator was read
}

func (a *articleReader) Read(p []byte) (n int, err error) {
	for n < len(p) {
		if len(a.pending) == 0 {
			if a.done {
				if n > 0 {
					return n, nil
				}
				return 0, io.EOF
			}
			if n > 0 && a.c.r.Buffered() == 0 {
				return n, nil // don't wait for the network with data in hand
			}
			a.c.deadline()
			line, err := a.c.r.ReadSlice('\n')
			if err != nil && err != bufio.ErrBufferFull && len(line) == 0 {
				if n > 0 {
					return n, nil
				}
				return 0, err
			}
			if a.lineStart && len(line) == 3 && line[0] == '.' && line[1] == '\r' && line[2] == '\n' {
				a.done = true
			}
			a.lineStart = len(line) > 0 && line[len(line)-1] == '\n'
			a.pending = line
		}
		k := copy(p[n:], a.pending)
		a.pending = a.pending[k:]
		n += k
	}
	return n, nil
}
