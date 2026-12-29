//go:build linux

package mount

import (
	"bytes"
	"errors"
	"io"
	"math/rand"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/archive"
	"github.com/godver3/cli_debrid/engine/internal/archive/rartest"
	"github.com/godver3/cli_debrid/engine/internal/engine"
	"github.com/godver3/cli_debrid/engine/internal/nntp"
	"github.com/godver3/cli_debrid/engine/internal/nntptest"
	"github.com/godver3/cli_debrid/engine/internal/store"
)

func random(seed int64, n int) []byte {
	b := make([]byte, n)
	rand.New(rand.NewSource(seed)).Read(b)
	copy(b, []byte{0x1A, 0x45, 0xDF, 0xA3}) // a real MKV start: archive members are header-checked
	return b
}

func fuseAvailable(t *testing.T) {
	t.Helper()
	if _, err := os.Stat("/dev/fuse"); err != nil {
		t.Skip("no /dev/fuse")
	}
	if _, err := exec.LookPath("fusermount3"); err != nil {
		if _, err := exec.LookPath("fusermount"); err != nil {
			t.Skip("no fusermount")
		}
	}
}

func waitReady(t *testing.T, e *engine.Engine, id string) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		j, _, _ := e.Store.Get(id)
		if j.Status == store.Ready {
			return
		}
		if j.Status == store.Failed {
			t.Fatalf("import failed: %s", j.Error)
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("import timed out")
}

func names(t *testing.T, dir string) []string {
	t.Helper()
	ents, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var out []string
	for _, e := range ents {
		out = append(out, e.Name())
	}
	sort.Strings(out)
	return out
}

func TestMountServesJobsThroughFUSE(t *testing.T) {
	fuseAvailable(t)
	s := nntptest.Start(t)
	host, port := s.Addr()
	e, err := engine.New(engine.Config{
		DataDir: t.TempDir(), MountPath: "unused",
		Providers: []nntp.Provider{{Name: "t", Host: host, Port: port, MaxConns: 8, Timeout: 5 * time.Second}},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer e.Close()

	movie := random(1, 500_000)
	j, err := e.Submit(nntptest.PostNZB(s, "m", nntptest.File{Name: "Movie.2024.mkv", Data: movie}), "Movie.2024", "movies", "")
	if err != nil {
		t.Fatal(err)
	}
	waitReady(t, e, j.ID)

	dir := t.TempDir()
	srv, err := Mount(e, dir, Options{UID: uint32(os.Getuid()), GID: uint32(os.Getgid())}, nil)
	if err != nil {
		t.Skipf("mount not permitted here: %v", err)
	}
	defer srv.Unmount()

	if got := strings.Join(names(t, dir), ","); got != "__all__,__bad__,nzbs,torrents" {
		t.Fatalf("root %v", got)
	}
	if got := names(t, filepath.Join(dir, "torrents")); len(got) != 0 {
		t.Fatalf("usenet job listed under torrents: %v", got)
	}
	path := filepath.Join(dir, "__all__", "Movie.2024", "Movie.2024.mkv")
	got, err := os.ReadFile(path)
	if err != nil || !bytes.Equal(got, movie) {
		t.Fatalf("full read through FUSE: err %v, equal %v", err, bytes.Equal(got, movie))
	}
	if same, _ := os.ReadFile(filepath.Join(dir, "nzbs", "Movie.2024", "Movie.2024.mkv")); !bytes.Equal(same, movie) {
		t.Fatal("nzbs/ view differs")
	}
	f, _ := os.Open(path)
	rnd := rand.New(rand.NewSource(2))
	for i := 0; i < 40; i++ {
		off := rnd.Int63n(int64(len(movie)))
		buf := make([]byte, 1+rnd.Intn(200_000))
		n, err := f.ReadAt(buf, off)
		end := min(off+int64(len(buf)), int64(len(movie)))
		if int64(n) != end-off || !bytes.Equal(buf[:n], movie[off:end]) || (err != nil && err != io.EOF) {
			t.Fatalf("ReadAt %d@%d: n=%d err=%v", len(buf), off, n, err)
		}
	}
	// An open, read file shows as a stream ("now playing"); closing ends it.
	// (Reads here come from the kernel page cache after the full read
	// above, so BytesRead may stay 0; only reads reaching us count.)
	if ss := e.Streams(); len(ss) != 1 || ss[0].File != "Movie.2024.mkv" || ss[0].Folder != "Movie.2024" ||
		ss[0].Protocol != "usenet" {
		f.Close()
		t.Fatalf("streams while open: %+v", ss)
	}
	f.Close()
	for i := 0; i < 50 && len(e.Streams()) > 0; i++ {
		time.Sleep(20 * time.Millisecond)
	}
	if ss := e.Streams(); len(ss) != 0 {
		t.Fatalf("stream still listed after close: %+v", ss)
	}
	if st, _ := os.Stat(path); st.Size() != int64(len(movie)) || st.Mode().Perm() != 0o444 {
		t.Fatalf("stat %v %v", st.Size(), st.Mode())
	}
	if err := os.WriteFile(path, []byte("x"), 0o644); err == nil {
		t.Fatal("write succeeded on a read-only mount")
	}

	// A RAR set imported after mounting shows up without a remount.
	ep := random(3, 300_000)
	vols := rartest.Write(rartest.RAR4, []rartest.Member{{Name: "Show.S01E01.mkv", Data: ep}}, 80_000)
	var files []nntptest.File
	for i, v := range vols {
		files = append(files, nntptest.File{Name: "show.s01e01.part0" + string(rune('1'+i)) + ".rar", Data: v})
	}
	j2, err := e.Submit(nntptest.PostNZB(s, "r", files...), "Show.S01E01", "tv", "")
	if err != nil {
		t.Fatal(err)
	}
	waitReady(t, e, j2.ID)
	time.Sleep(dirTTL + 200*time.Millisecond)
	if got := names(t, filepath.Join(dir, "__all__")); len(got) != 2 {
		t.Fatalf("after second import: %v", got)
	}
	if got, err := os.ReadFile(filepath.Join(dir, "__all__", "Show.S01E01", "Show.S01E01.mkv")); err != nil || !bytes.Equal(got, ep) {
		t.Fatalf("RAR member through FUSE: %v", err)
	}

	// Playback hitting an article missing everywhere marks the file broken
	// for cli_debrid's repair (the read itself fails with EIO).
	gone := random(4, 300_000)
	j3, err := e.Submit(nntptest.PostNZB(s, "g", nntptest.File{Name: "Gone.mkv", Data: gone}), "Gone", "movies", "")
	if err != nil {
		t.Fatal(err)
	}
	waitReady(t, e, j3.ID)
	s.Remove("g0.3@test")
	time.Sleep(dirTTL + 200*time.Millisecond)
	if _, err := os.ReadFile(filepath.Join(dir, "__all__", "Gone", "Gone.mkv")); err == nil {
		t.Fatal("read of a file with a missing article succeeded")
	}
	if g, _, _ := e.Store.Get(j3.ID); g.Health == nil || g.Health.Status != "broken" ||
		len(g.Health.Broken) != 1 || g.Health.Broken[0].Via != "playback" || g.Health.Broken[0].Segment != "g0.3@test" {
		t.Fatalf("playback miss not recorded: %+v", g.Health)
	}

	// Deleted jobs disappear.
	if err := e.Delete(j.ID); err != nil {
		t.Fatal(err)
	}
	time.Sleep(dirTTL + 200*time.Millisecond)
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) && !errors.Is(err, syscall.ENOENT) {
		t.Fatalf("deleted job still visible: %v", err)
	}
}

// Subtitles can be saved into a job folder through the mount (cli_debrid's
// subtitle downloader, Bazarr); nothing else can be written.
func TestMountSidecarWrites(t *testing.T) {
	fuseAvailable(t)
	movie := random(5, 200_000)
	e, _ := readyEngine(t, movie)
	dir := t.TempDir()
	srv, err := Mount(e, dir, Options{UID: uint32(os.Getuid()), GID: uint32(os.Getgid())}, nil)
	if err != nil {
		t.Skipf("mount not permitted here: %v", err)
	}
	defer srv.Unmount()
	folder := filepath.Join(dir, "__all__", "Movie")
	srt := filepath.Join(folder, "Movie.en.srt")

	if err := syscall.Access(folder, 2 /* W_OK */); err != nil {
		t.Fatalf("job folder not writable: %v", err)
	}
	if err := os.WriteFile(srt, []byte("first version, longer"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(srt, []byte("second"), 0o644); err != nil { // O_TRUNC rewrite
		t.Fatal(err)
	}
	if got, err := os.ReadFile(srt); err != nil || string(got) != "second" {
		t.Fatalf("read back %q, %v", got, err)
	}
	if got := strings.Join(names(t, folder), ","); got != "Movie.en.srt,Movie.mkv" {
		t.Fatalf("listing %s", got)
	}
	if err := os.WriteFile(filepath.Join(folder, "notes.txt"), []byte("x"), 0o644); !errors.Is(err, syscall.EROFS) {
		t.Fatalf("non-subtitle create: %v", err)
	}
	if _, err := os.OpenFile(filepath.Join(folder, "Movie.mkv"), os.O_WRONLY, 0); !errors.Is(err, syscall.EROFS) {
		t.Fatalf("write-open of a streamed file: %v", err)
	}
	if err := os.Remove(filepath.Join(folder, "Movie.mkv")); !errors.Is(err, syscall.EROFS) {
		t.Fatalf("delete of a streamed file: %v", err)
	}
	if err := os.Remove(srt); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(names(t, folder), ","); got != "Movie.mkv" {
		t.Fatalf("after delete %s", got)
	}
}

// A volume fix moves a file's bytes and can correct its size: the next open
// sees both, not the kernel's cached pages.
func TestVolumeFixReachesTheMount(t *testing.T) {
	fuseAvailable(t)
	s := nntptest.Start(t)
	host, port := s.Addr()
	e, err := engine.New(engine.Config{
		DataDir: t.TempDir(), MountPath: "unused",
		Providers: []nntp.Provider{{Name: "t", Host: host, Port: port, MaxConns: 8, Timeout: 5 * time.Second}},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer e.Close()

	// Three volumes joined 0, 2, 1 the way cli_mount did it: the start of
	// volume 1 is used twice and its end is cut short.
	const part = 4_000
	movie := random(3, 55_000)
	vols := rartest.Write(rartest.RAR5, []rartest.Member{{Name: "movie.mkv", Data: movie}}, 20_000)
	var segs []engine.MappedSegment
	var off int64
	add := func(id string, n, at int64) {
		segs = append(segs, engine.MappedSegment{ID: id, Start: off, End: off + n - 1, DataStart: at})
		off += n
	}
	arts := make([][]nntptest.Article, len(vols))
	for i, v := range vols {
		arts[i] = nntptest.Post("v"+string(rune('0'+i)), "x", v, part)
		s.Add(arts[i]...)
	}
	for _, i := range []int{0, 2, 1} {
		in, err := archive.ParseVolume(bytes.NewReader(vols[i]), int64(len(vols[i])))
		if err != nil {
			t.Fatal(err)
		}
		from, to := in.Parts[0].Offset, in.Parts[0].Offset+in.Parts[0].Length
		for k, a := range arts[i] {
			lo, hi := max(from, int64(k)*part), min(to, int64(k+1)*part)
			if hi <= lo {
				continue
			}
			if i == 1 && hi == to {
				hi -= 20
			}
			add(a.ID, hi-lo, lo-int64(k)*part)
			if i == 2 && k == 0 {
				add(arts[1][0].ID, 700, 0)
			}
		}
	}
	j, err := e.ImportMapped(engine.NewID(), "Movie", "", nil, []engine.MappedFileSpec{{Name: "Movie.mkv", Segments: segs}})
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	srv, err := Mount(e, dir, Options{UID: uint32(os.Getuid()), GID: uint32(os.Getgid())}, nil)
	if err != nil {
		t.Skipf("mount not permitted here: %v", err)
	}
	defer srv.Unmount()
	path := filepath.Join(dir, "__all__", "Movie", "Movie.mkv")
	if b, err := os.ReadFile(path); err != nil || bytes.Equal(b, movie) {
		t.Fatalf("setup: %v", err)
	}
	e.StartVolumeCheck(false)
	for end := time.Now().Add(5 * time.Second); e.VolumeCheckStatus(false).Run.Status != "completed"; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("check never finished")
		}
	}
	for end := time.Now().Add(5 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		err := e.FixVolumes(j.ID) // the kernel releases a closed file a moment later
		if err == nil {
			break
		}
		if err != engine.ErrVolumeBusy || time.Now().After(end) {
			t.Fatalf("%v: %+v", err, e.VolumeCheckStatus(false).Files)
		}
	}
	for end := time.Now().Add(5 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		b, err := os.ReadFile(path)
		if err == nil && bytes.Equal(b, movie) {
			return
		}
		if time.Now().After(end) {
			t.Fatalf("the mount still serves the old bytes: %v, %d of %d", err, len(b), len(movie))
		}
	}
}
