//go:build linux

package mount

import (
	"errors"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/engine"
	"github.com/godver3/cli_debrid/engine/internal/store"
)

// Plex mode: a delete on the mount takes that one file. The rest of a pack
// stays, the torrent's job stays (the account sync would add it again), and
// the file comes back when cli_debrid picks it again.
func TestMountDelete(t *testing.T) {
	fuseAvailable(t)
	e, err := engine.New(engine.Config{DataDir: t.TempDir(), MountPath: "unused", AllowDelete: true}, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer e.Close()
	pack := []engine.DebridFile{{Name: "Show.S01E01.mkv", Size: 1000, Ref: "rd:A:1"}, {Name: "Show.S01E02.mkv", Size: 1000, Ref: "rd:A:2"}}
	if _, err := e.AddDebrid("rd-A", "Show.S01", "", "rd", pack); err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	// Owned by someone else: the media server often runs as another user.
	srv, err := Mount(e, dir, Options{UID: uint32(os.Getuid()) + 1, GID: uint32(os.Getgid()) + 1}, nil)
	if err != nil {
		t.Skipf("mount not permitted here: %v", err)
	}
	defer srv.Unmount()
	folder := filepath.Join(dir, "__all__", "Show.S01")
	if err := syscall.Access(folder, 2 /* W_OK */); err != nil {
		t.Fatalf("folder not writable: %v", err)
	}
	if err := os.Remove(filepath.Join(folder, "Show.S01E01.mkv")); err != nil {
		t.Fatalf("delete: %v", err)
	}
	if got := strings.Join(names(t, folder), ","); got != "Show.S01E02.mkv" {
		t.Fatalf("after deleting E01: %s", got)
	}
	if err := syscall.Rmdir(folder); !errors.Is(err, syscall.ENOTEMPTY) {
		t.Fatalf("rmdir with an episode left: %v", err)
	}
	if err := os.Remove(filepath.Join(folder, "Show.S01E02.mkv")); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Rmdir(folder); err != nil && !errors.Is(err, syscall.ENOENT) {
		t.Fatalf("rmdir of the emptied folder: %v", err)
	}
	if j, _, err := e.Store.Get("rd-A"); err != nil || len(j.Removed) != 2 {
		t.Fatalf("the torrent's job must stay: %+v, %v", j, err)
	}
	if n, err := e.RestoreFiles("rd-A", []string{"show.s01e02.mkv", "other.mkv"}); n != 1 || err != nil {
		t.Fatalf("restored %d, %v", n, err)
	}
	time.Sleep(dirTTL + 200*time.Millisecond)
	if got := strings.Join(names(t, folder), ","); got != "Show.S01E02.mkv" {
		t.Fatalf("after restore: %s", got)
	}
	// A file a repair hid is not brought back.
	if _, err := e.AckReplacement(engine.AckRequest{InfoHash: "rd-A", FileName: "Show.S01E02.mkv", CliDebridID: 1}); err != nil {
		t.Fatal(err)
	}
	if n, err := e.RestoreFiles("rd-A", []string{"Show.S01E02.mkv"}); n != 0 || err != nil {
		t.Fatalf("a repaired file came back: %d, %v", n, err)
	}
}

// The last file of an NZB takes the job with it.
func TestMountDeleteNZB(t *testing.T) {
	fuseAvailable(t)
	e, _ := readyEngineWith(t, random(6, 200_000), func(c *engine.Config) { c.AllowDelete = true })
	dir := t.TempDir()
	srv, err := Mount(e, dir, Options{UID: uint32(os.Getuid()), GID: uint32(os.Getgid())}, nil)
	if err != nil {
		t.Skipf("mount not permitted here: %v", err)
	}
	defer srv.Unmount()
	path := filepath.Join(dir, "__all__", "Movie", "Movie.mkv")
	id := e.Store.List()[0].ID
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if _, _, err := e.Store.Get(id); !errors.Is(err, store.ErrNotFound) {
		t.Fatalf("job still there: %v", err)
	}
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("still visible: %v", err)
	}
}

// The WebDAV share takes the same deletes: a file, or a job folder with
// everything in it, never a top folder.
func TestWebDAVDelete(t *testing.T) {
	e, err := engine.New(engine.Config{DataDir: t.TempDir(), MountPath: "unused", AllowDelete: true}, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer e.Close()
	for _, id := range []string{"A", "B"} {
		if _, err := e.AddDebrid("rd-"+id, "Show."+id, "", "rd", []engine.DebridFile{
			{Name: "E01.mkv", Size: 1000, Ref: "rd:" + id + ":1"}, {Name: "E02.mkv", Size: 1000, Ref: "rd:" + id + ":2"}}); err != nil {
			t.Fatal(err)
		}
	}
	srv := httptest.NewServer(WebDAVHandler(e, WebDAVOptions{User: "u", Password: "p"}, nil))
	defer srv.Close()
	del := func(path string, auth bool, want int) {
		t.Helper()
		if r := davDo(t, srv, "DELETE", path, nil, auth); r.StatusCode != want {
			t.Fatalf("DELETE %s: %d, want %d", path, r.StatusCode, want)
		}
	}
	del("/__all__/Show.A/E01.mkv", false, 401)
	del("/__all__/", true, 405)
	del("/", true, 405)
	del("/__all__/Show.A/none.mkv", true, 404)
	del("/__all__/Show.A/E01.mkv", true, 204)
	if f, ok := e.Folder("__all__", "Show.A"); !ok || len(f.Entries) != 1 || f.Entries[0].Name != "E02.mkv" {
		t.Fatalf("after deleting E01: %+v", f)
	}
	del("/__all__/Show.B/", true, 204)
	if got := e.Folders("__all__"); len(got) != 1 || got[0].Name != "Show.A" {
		t.Fatalf("after deleting Show.B: %+v", got)
	}
}
