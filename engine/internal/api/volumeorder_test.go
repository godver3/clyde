package api

import (
	"testing"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/archive/rartest"
	"github.com/godver3/cli_debrid/engine/internal/engine"
	"github.com/godver3/cli_debrid/engine/internal/nntptest"
)

// The field names here are what the Automation page reads.
func TestVolumeOrderAPI(t *testing.T) {
	h := newHarness(t)
	vols := rartest.Write(rartest.RAR4, []rartest.Member{{Name: "m.mkv", Data: random(1, 50_000)}}, 20_000)
	var segs []engine.MappedSegment
	var off int64
	for _, i := range []int{0, 2, 1} { // joined in the wrong order; one article per volume
		a := nntptest.Post("v"+string(rune('0'+i)), "x.part0"+string(rune('1'+i))+".rar", vols[i], 30_000)
		h.s.Add(a...)
		n := int64(len(vols[i])) - 200
		segs = append(segs, engine.MappedSegment{ID: a[0].ID, Start: off, End: off + n - 1, DataStart: 100})
		off += n
	}
	j, err := h.e.ImportMapped(engine.NewID(), "Movie", "", nil, []engine.MappedFileSpec{{Name: "m.mkv", Segments: segs}})
	if err != nil {
		t.Fatal(err)
	}
	var st struct {
		Run      struct{ Status string }
		Migrated int
		Checked  int
		Estimate int64 `json:"estimate_bytes"`
		Files    []struct {
			JobID  string `json:"job_id"`
			Folder string
			File   string
			Status string
		}
	}
	if code := h.do("GET", "/volume-order?estimate=1", nil, &st); code != 200 || st.Migrated != 1 || st.Estimate == 0 || st.Run.Status != "idle" {
		t.Fatalf("before: %d %+v", code, st)
	}
	if code := h.do("POST", "/volume-order/run", nil, nil); code != 202 {
		t.Fatalf("run: %d", code)
	}
	for end := time.Now().Add(5 * time.Second); st.Run.Status != "completed"; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("never finished")
		}
		h.do("GET", "/volume-order", nil, &st)
	}
	if st.Checked != 1 || len(st.Files) != 1 || st.Files[0].JobID != j.ID || st.Files[0].Folder != "Movie" || st.Files[0].File != "m.mkv" {
		t.Fatalf("after: %+v", st)
	}
	for path, want := range map[string]int{"replace/none": 409, "fix/none": 404, "undo/none": 409, "nope/" + j.ID: 404} {
		if code := h.do("POST", "/volume-order/"+path, nil, nil); code != want {
			t.Errorf("%s: %d, want %d", path, code, want)
		}
	}
	if code := h.do("POST", "/volume-order/stop", nil, nil); code != 200 {
		t.Errorf("stop: %d", code)
	}
}
