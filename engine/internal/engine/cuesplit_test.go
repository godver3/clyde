package engine

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"testing"

	"github.com/godver3/cli_debrid/engine/internal/job"
	"github.com/godver3/cli_debrid/engine/internal/nntptest"
	"github.com/godver3/cli_debrid/engine/internal/store"
)

const testCue = "\xef\xbb\xbfREM DATE 1994\r\nPERFORMER \"Rusted Root\"\r\nTITLE \"When I Woke\"\r\nFILE \"26898700d3fd90d03b639b9682ab55af.flac\" WAVE\r\n" +
	"  TRACK 01 AUDIO\r\n    TITLE \"Drum Trip\"\r\n    INDEX 01 00:00:00\r\n" +
	"  TRACK 02 AUDIO\r\n    TITLE \"Ecstasy\"\r\n    PERFORMER \"Rusted Root\"\r\n    INDEX 00 00:06:50\r\n    INDEX 01 00:07:10\r\n" +
	"  TRACK 03 AUDIO\r\n    TITLE \"Send Me on My Way\"\r\n    INDEX 01 00:15:00\r\n"

func TestParseCue(t *testing.T) {
	cue, err := parseCue([]byte(testCue))
	if err != nil {
		t.Fatal(err)
	}
	if cue.Performer != "Rusted Root" || cue.Title != "When I Woke" || cue.Date != "1994" || len(cue.Files) != 1 {
		t.Fatalf("%+v", cue)
	}
	f := cue.Files[0]
	if f.Name != "26898700d3fd90d03b639b9682ab55af.flac" || len(f.Tracks) != 3 || f.Tracks[1].Start != 7*75+10 || f.Tracks[2].Title != "Send Me on My Way" {
		t.Fatalf("%+v", f)
	}
}

// A real FLAC image cut by a cue sheet: every track decodes cleanly, with its length and tags.
func TestCutTracksDecode(t *testing.T) {
	ff, err := exec.LookPath("ffmpeg")
	if err != nil {
		t.Skip("ffmpeg not installed")
	}
	probe, _ := exec.LookPath("ffprobe")
	dir := t.TempDir()
	img := filepath.Join(dir, "img.flac")
	// 22 s of tones; no seek table, so frames are found by estimate.
	cmd := exec.Command(ff, "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=22:sample_rate=44100", "-ac", "2", "-c:a", "flac", img)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("%v %s", err, out)
	}
	data, _ := os.ReadFile(img)
	cue, _ := parseCue([]byte(testCue))
	cuts, err := cutTracks(context.Background(), bytes.NewReader(data), int64(len(data)), cue, cue.Files[0])
	if err != nil {
		t.Fatal(err)
	}
	want := []float64{7.13, 7.87, 7.0}
	for i, c := range cuts {
		track := append(append([]byte(nil), c.head...), data[c.from:c.to]...)
		p := filepath.Join(dir, c.name)
		os.WriteFile(p, track, 0o644)
		if out, err := exec.Command(ff, "-v", "error", "-i", p, "-f", "null", "-").CombinedOutput(); err != nil || len(out) > 0 {
			t.Fatalf("%s: decode: %v %s", c.name, err, out)
		}
		if probe == "" {
			continue
		}
		out, err := exec.Command(probe, "-v", "quiet", "-print_format", "json", "-show_format", p).Output()
		if err != nil {
			t.Fatal(err)
		}
		var f struct {
			Format struct {
				Duration string            `json:"duration"`
				Tags     map[string]string `json:"tags"`
			} `json:"format"`
		}
		json.Unmarshal(out, &f)
		d, _ := strconv.ParseFloat(f.Format.Duration, 64)
		if d < want[i]-0.15 || d > want[i]+0.15 {
			t.Errorf("%s: %.2f s, want about %.2f", c.name, d, want[i])
		}
		if f.Format.Tags["TITLE"] != cue.Files[0].Tracks[i].Title || f.Format.Tags["ALBUM"] != "When I Woke" || f.Format.Tags["track"] == "" && f.Format.Tags["TRACKNUMBER"] == "" {
			t.Errorf("%s: tags %v", c.name, f.Format.Tags)
		}
	}
	if cuts[0].name != "01 - Drum Trip.flac" || cuts[2].to != int64(len(data)) {
		t.Fatalf("%+v", cuts)
	}
}

// End to end: a music job posting an image and its cue gets a file per track, read
// through the job's own reader; the same post as a film gets nothing extra.
func TestCueImageJobGetsTracks(t *testing.T) {
	ff, err := exec.LookPath("ffmpeg")
	if err != nil {
		t.Skip("ffmpeg not installed")
	}
	dir := t.TempDir()
	img := filepath.Join(dir, "img.flac")
	if out, err := exec.Command(ff, "-v", "error", "-f", "lavfi", "-i", "sine=f=330:d=22:sample_rate=44100", "-ac", "2", "-c:a", "flac", img).CombinedOutput(); err != nil {
		t.Fatalf("%v %s", err, out)
	}
	flac, _ := os.ReadFile(img)
	for _, cat := range []string{MusicCategory, "movies"} {
		s := nntptest.Start(t)
		e := newEngine(t, s, func(c *Config) { c.AllowedExt = []string{"mkv", "flac"} })
		nzb := nntptest.PostNZB(s, "m", nntptest.File{Name: "26898700d3fd90d03b639b9682ab55af.flac", Data: flac},
			nntptest.File{Name: "Rusted Root - When I Woke.cue", Data: []byte(testCue)})
		j, _ := e.Submit(nzb, "Rusted.Root-When.I.Woke", cat, "")
		if got := waitDone(t, e, j.ID); got.Status != store.Ready {
			t.Fatalf("%s: %s %s", cat, got.Status, got.Error)
		}
		_, res, _ := e.Store.Get(j.ID)
		var tracks []job.Entry
		for _, en := range res.Entries {
			if len(en.Prefix) > 0 {
				tracks = append(tracks, en)
			}
		}
		if cat != MusicCategory {
			if len(tracks) != 0 {
				t.Fatalf("a film job got tracks: %v", tracks)
			}
			continue
		}
		if len(tracks) != 3 || tracks[2].Name != "03 - Send Me on My Way.flac" {
			t.Fatalf("tracks %+v", tracks)
		}
		files, err := e.Files(j.ID)
		if err != nil {
			t.Fatal(err)
		}
		for _, tr := range tracks {
			b := make([]byte, tr.Size)
			if n, err := files.Entry(tr).ReadAt(b, 0); int64(n) != tr.Size || (err != nil && err != io.EOF) {
				t.Fatalf("%s: %d %v", tr.Name, n, err)
			}
			p := filepath.Join(dir, tr.Name)
			os.WriteFile(p, b, 0o644)
			if out, err := exec.Command(ff, "-v", "error", "-i", p, "-f", "null", "-").CombinedOutput(); err != nil || len(out) > 0 {
				t.Fatalf("%s: decode: %v %s", tr.Name, err, out)
			}
		}
	}
}
