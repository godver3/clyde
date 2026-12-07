package engine

import (
	"testing"

	"github.com/godver3/cli_debrid/engine/internal/job"
)

func TestAudioShownOnlyForMusicJobs(t *testing.T) {
	e := &Engine{cfg: Config{AllowedExt: []string{"mkv"}}}
	res := &job.Result{Entries: []job.Entry{{Name: "01 - Track.FLAC"}}}
	if e.HiddenByExtension(MusicCategory, res) {
		t.Error("a music job's FLAC must be shown")
	}
	if !e.HiddenByExtension("movies", res) {
		t.Error("a movie job's FLAC must stay hidden")
	}
	if !e.shown("movies", "a.mkv") || e.shown(MusicCategory, "a.nfo") {
		t.Error("allowed extensions must keep working")
	}
}
