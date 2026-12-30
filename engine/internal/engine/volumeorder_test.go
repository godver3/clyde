package engine

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/archive"
	"github.com/godver3/cli_debrid/engine/internal/archive/rartest"
	"github.com/godver3/cli_debrid/engine/internal/nntptest"
	"github.com/godver3/cli_debrid/engine/internal/store"
)

const volPart = 4_000

// migrated posts movie as a stored RAR set and imports it the way cli_mount
// did, with its volumes joined in the given order.
func migrated(t *testing.T, s *nntptest.Server, e *Engine, rar int, movie []byte, order []int, name func(i int) string) string {
	t.Helper()
	return migratedCut(t, s, e, rar, movie, order, name, false, 0)
}

// migratedCut also cuts the map the way cli_mount did when it sorted the last
// volume too early (order must end "last, second to last"): both volumes lose
// their end, and the start of its first article follows the last
// volume's first article. With lead, another file of that size comes first in
// the set, so the movie begins inside the first volume.
func migratedCut(t *testing.T, s *nntptest.Server, e *Engine, rar int, movie []byte, order []int, name func(i int) string, cut bool, lead int) string {
	t.Helper()
	members := []rartest.Member{{Name: "movie.mkv", Data: movie}}
	if lead > 0 {
		members = append([]rartest.Member{{Name: "other.mkv", Data: data(9, lead)}}, members...)
	}
	vols := rartest.Write(rar, members, 20_000)
	var segs []MappedSegment
	var off int64
	posted := map[int][]nntptest.Article{}
	for i, v := range vols {
		posted[i] = nntptest.Post(fmt.Sprintf("%s-v%d", t.Name(), i), name(i), v, volPart)
		s.Add(posted[i]...)
	}
	for _, i := range order {
		in, err := archive.ParseVolume(bytes.NewReader(vols[i]), int64(len(vols[i])))
		if err != nil {
			t.Fatal(err)
		}
		part := in.Parts[len(in.Parts)-1]
		from, to := part.Offset, part.Offset+part.Length
		for k, a := range posted[i] {
			lo, hi := max(from, int64(k)*volPart), min(to, int64(k+1)*volPart)
			if hi <= lo {
				continue
			}
			segs = append(segs, MappedSegment{ID: a.ID, Start: off, End: off + hi - lo - 1, DataStart: lo - int64(k)*volPart})
			off += hi - lo
		}
	}
	if cut {
		last := posted[order[len(order)-2]][0].ID
		var out []MappedSegment
		off = 0
		add := func(sg MappedSegment, n int64) {
			sg.Start, sg.End = off, off+n-1
			off += n
			out = append(out, sg)
		}
		for i, sg := range segs {
			n := sg.End - sg.Start + 1
			if i == len(segs)-1 || segs[i+1].ID == posted[order[len(order)-1]][0].ID {
				n -= 30
			}
			add(sg, n)
			if sg.ID == last {
				add(MappedSegment{ID: posted[order[len(order)-1]][0].ID}, 700)
			}
		}
		segs = out
	}
	j, err := e.ImportMapped(NewID(), "Movie", "", nil, []MappedFileSpec{{Name: "Renamed.mkv", Segments: segs}})
	if err != nil {
		t.Fatal(err)
	}
	return j.ID
}

func scrambled(i int) string { return fmt.Sprintf("%x", (i+3)*7919) }
func partName(i int) string  { return fmt.Sprintf("x.part%02d.rar", i+1) }

func runVolumeCheck(t *testing.T, e *Engine) VolumeStatus {
	t.Helper()
	e.StartVolumeCheck(true)
	for end := time.Now().Add(10 * time.Second); time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
		if st := e.VolumeCheckStatus(false); st.Run.Status == "completed" {
			return st
		}
	}
	t.Fatal("check never finished")
	return VolumeStatus{}
}

func readJob(t *testing.T, e *Engine, id string) []byte {
	t.Helper()
	fs, err := e.Files(id)
	if err != nil {
		t.Fatal(err)
	}
	_, res, _ := e.Store.Get(id)
	r := fs.Entry(res.Entries[0])
	b := make([]byte, res.Entries[0].Size)
	if n, err := r.ReadAt(b, 0); n != len(b) || (err != nil && err != io.EOF) {
		t.Fatalf("read %d of %d: %v", n, len(b), err)
	}
	return b
}

func TestSwappedVolumesAreFoundFixedAndUndone(t *testing.T) {
	movie := data(5, 130_000) // 7 volumes, the last one short
	for _, c := range []struct {
		name  string
		rar   int
		order []int
		named func(int) string
		cut   bool
		lead  int
	}{
		{"rar5 scrambled names", 5, []int{0, 1, 3, 2, 4, 5, 6}, scrambled, false, 0},
		{"rar5 first and last moved", 5, []int{6, 1, 2, 0, 4, 5, 3}, scrambled, false, 0},
		{"rar4 by name", 4, []int{0, 2, 1, 3, 4, 6, 5}, partName, false, 0},
		{"last volume early, cut wrongly", 5, []int{0, 1, 2, 3, 4, 6, 5}, scrambled, true, 0},
		{"begins inside a shared volume", 5, []int{0, 1, 2, 3, 4, 6, 5}, partName, true, 9_000},
		{"rar4 cut wrongly", 4, []int{0, 1, 2, 3, 4, 6, 5}, partName, true, 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := nntptest.Start(t)
			e := newEngine(t, s, nil)
			id := migratedCut(t, s, e, c.rar, movie, c.order, c.named, c.cut, c.lead)
			broken := readJob(t, e, id)
			if bytes.Equal(broken, movie) {
				t.Fatal("setup: the file isn't out of order")
			}
			st := runVolumeCheck(t, e)
			if len(st.Files) != 1 || st.Files[0].Status != VolumesSwapped || st.Files[0].Volumes != 7 {
				t.Fatalf("not found: %+v", st.Files)
			}
			playing := e.OpenStream(id, "Renamed.mkv", 1)
			if err := e.FixVolumes(id); err != ErrVolumeBusy {
				t.Fatalf("fixed while playing: %v", err)
			}
			e.CloseStream(playing)
			rev, asked := e.ContentRevision(id), len(s.BodyOrder())
			if err := e.FixVolumes(id); err != nil {
				t.Fatal(err)
			}
			if len(s.BodyOrder()) != asked {
				t.Fatal("a fix must not download anything")
			}
			if !bytes.Equal(readJob(t, e, id), movie) {
				t.Fatal("still out of order after the fix")
			}
			if j, _, _ := e.Store.Get(id); j.Size != int64(len(movie)) {
				t.Fatalf("size after the fix: %d", j.Size)
			}
			if e.ContentRevision(id) == rev {
				t.Fatal("the mount wasn't told the bytes changed")
			}
			if err := e.FixVolumes(id); err != ErrVolumeNotFixed {
				t.Fatalf("second fix: %v", err)
			}
			if st := runVolumeCheck(t, e); len(st.Files) != 0 {
				t.Fatalf("a fixed file is reported again: %+v", st.Files)
			}
			if err := e.UndoVolumes(id); err != nil {
				t.Fatal(err)
			}
			if !bytes.Equal(readJob(t, e, id), broken) {
				t.Fatal("undo didn't bring the old bytes back")
			}
		})
	}
}

// A map that only lost the end of its last article is told apart from one with
// volumes out of order.
func TestOnlyTheEndCut(t *testing.T) {
	for _, c := range []struct {
		f    VolumeFile
		want bool
	}{
		{VolumeFile{Order: []int{0, 5, 5, 9}, Tail: map[int]int64{8: 100}}, true},
		{VolumeFile{Order: []int{0, 5, 5, 9}, Tail: map[int]int64{4: 100}}, false},
		{VolumeFile{Order: []int{0, 5, 5, 9}, Tail: map[int]int64{4: 100, 8: 100}}, false},
		{VolumeFile{Order: []int{0, 5, 6, 9}, Tail: map[int]int64{8: 100}, Dropped: 1}, false},
		{VolumeFile{Order: []int{5, 9, 0, 5}, Moved: 2}, false},
		{VolumeFile{}, false},
	} {
		if got := c.f.onlyCutEnd(); got != c.want {
			t.Errorf("%+v: %v", c.f, got)
		}
	}
	s := nntptest.Start(t)
	e := newEngine(t, s, nil)
	id := migrated(t, s, e, 5, data(5, 130_000), []int{0, 1, 3, 2, 4, 5, 6}, scrambled)
	runVolumeCheck(t, e)
	e.volumes.mu.Lock()
	f := &e.volumes.st.Files[id][0]
	f.Moved, f.Order, f.Tail = 0, []int{0, 9}, map[int]int64{8: 100}
	e.volumes.mu.Unlock()
	if st := e.VolumeCheckStatus(false); len(st.Files) != 1 || !st.Files[0].CutEnd || st.Files[0].Tail != nil {
		t.Fatalf("not in the API answer: %+v", st.Files)
	}
}

func TestVolumesLeftAlone(t *testing.T) {
	movie := data(6, 130_000)
	skips := func(i int) string { // the poster skipped a number
		if i > 3 {
			i++
		}
		return partName(i)
	}
	for _, c := range []struct {
		name  string
		rar   int
		order []int
		named func(int) string
		want  string
	}{
		{"in order", 5, []int{0, 1, 2, 3, 4, 5, 6}, scrambled, ""},
		{"skipped number, nothing missing", 4, []int{0, 1, 2, 3, 4, 5, 6}, skips, ""},
		{"volume missing", 5, []int{0, 1, 2, 4, 5, 6}, scrambled, VolumesIncomplete},
		{"volume missing and swapped", 5, []int{0, 2, 1, 4, 5, 6}, scrambled, VolumesIncomplete},
		{"rar4 with scrambled names", 4, []int{0, 2, 1, 3, 4, 5, 6}, scrambled, VolumesUnknown},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := nntptest.Start(t)
			e := newEngine(t, s, nil)
			id := migrated(t, s, e, c.rar, movie, c.order, c.named)
			st := runVolumeCheck(t, e)
			got := ""
			if len(st.Files) > 0 {
				got = st.Files[0].Status
			}
			if got != c.want {
				t.Fatalf("got %q (%+v), want %q", got, st.Files, c.want)
			}
			if err := e.FixVolumes(id); err != ErrVolumeNotFixed {
				t.Fatalf("fix: %v", err)
			}
			err := e.ReplaceVolumes(id)
			j, _, _ := e.Store.Get(id)
			if c.want == VolumesIncomplete {
				if err != nil || j.Health == nil || len(j.Health.Broken) != 1 || j.Health.Broken[0].Reason != ReasonManifestInvalid {
					t.Fatalf("replace: %v %+v", err, j.Health)
				}
			} else if err != ErrVolumeNotFixed || j.Health != nil {
				t.Fatalf("a file with nothing missing was sent to repair: %v %+v", err, j.Health)
			}
		})
	}
}

// A crash between writing job.nzb and maps.bin is undone on the next start,
// and a check that was running carries on without repeating finished jobs.
func TestVolumeFixAndCheckSurviveRestart(t *testing.T) {
	s := nntptest.Start(t)
	dir := t.TempDir()
	e := newEngine(t, s, func(c *Config) { c.DataDir = dir })
	movie := data(7, 130_000)
	id := migrated(t, s, e, 5, movie, []int{0, 1, 3, 2, 4, 5, 6}, scrambled)
	broken := readJob(t, e, id)
	runVolumeCheck(t, e)
	if err := e.backupVolumes(id); err != nil {
		t.Fatal(err)
	}
	if err := store.WriteFile(filepath.Join(dir, "jobs", id, "job.nzb"), []byte("half written")); err != nil {
		t.Fatal(err)
	}
	e.volumes.mu.Lock()
	e.volumes.st.Run.Status = "running"
	e.saveVolumes()
	e.volumes.mu.Unlock()
	e.Close()
	asked := len(s.BodyOrder())
	e2 := newEngine(t, s, func(c *Config) { c.DataDir = dir })
	for end := time.Now().Add(5 * time.Second); e2.VolumeCheckStatus(false).Run.Status != "completed"; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the check didn't resume")
		}
	}
	if len(s.BodyOrder()) != asked {
		t.Fatal("a finished job was checked again")
	}
	if !bytes.Equal(readJob(t, e2, id), broken) {
		t.Fatal("the unfinished fix wasn't undone")
	}
	if _, err := os.Stat(e2.volumeBackup(id, volumePending)); err == nil {
		t.Fatal("marker left behind")
	}
	if err := e2.FixVolumes(id); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(readJob(t, e2, id), movie) {
		t.Fatal("not fixed after the restart")
	}
}

func TestVolumeCheckWaitsForPlayback(t *testing.T) {
	s := nntptest.Start(t)
	e := newEngine(t, s, nil)
	migrated(t, s, e, 5, data(8, 130_000), []int{0, 1, 3, 2, 4, 5, 6}, scrambled)
	if n := e.VolumeCheckStatus(true).Estimate; n < 6*volPart/2 || n > 8*volPart {
		t.Fatalf("estimate %d", n)
	}
	playing := e.OpenStream("other", "x.mkv", 10)
	e.StreamRead(playing, 0, 10)
	e.StartVolumeCheck(false)
	time.Sleep(150 * time.Millisecond)
	if st := e.VolumeCheckStatus(false); !st.Run.Paused || len(s.BodyOrder()) != 0 {
		t.Fatalf("checked during playback: %+v", st.Run)
	}
	if !e.StopVolumeCheck() {
		t.Fatal("couldn't stop")
	}
	for end := time.Now().Add(3 * time.Second); e.VolumeCheckStatus(false).Run.Status != "stopped"; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("never stopped")
		}
	}
}
