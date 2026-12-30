package engine

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os/exec"
	"path"
	"slices"
	"strings"

	"github.com/godver3/cli_debrid/engine/internal/health"
	"github.com/godver3/cli_debrid/engine/internal/job"
	"github.com/godver3/cli_debrid/engine/internal/nntp"
	"github.com/godver3/cli_debrid/engine/internal/nzb"
	"github.com/godver3/cli_debrid/engine/internal/store"
	"github.com/godver3/cli_debrid/engine/internal/stream"
)

// Playback-repair replacement calls, with the same request/response shapes
// cli_mount uses (database/nzb_playback_repair.py in cli_debrid).

// ReplacementError carries a cli_mount-compatible error code.
type ReplacementError struct{ Code, Message string }

func (e *ReplacementError) Error() string { return e.Message }

// VerifyResult answers "is the replacement playable?".
type VerifyResult struct {
	Status    string `json:"status"` // healthy, broken, unknown
	Reason    string `json:"reason,omitempty"`
	EntryName string `json:"entry_name,omitempty"`
	FileName  string `json:"file_name,omitempty"`
}

var mediaExt = map[string]bool{".mkv": true, ".mp4": true, ".avi": true, ".m4v": true, ".ts": true,
	".m2ts": true, ".mov": true, ".wmv": true, ".webm": true}

func isMedia(name string) bool { return mediaExt[strings.ToLower(path.Ext(name))] }

// VerifyReplacement checks the file of job jobID registered for cliID (or
// its only media file): a sampled article check (health_sample_percent),
// then reads of the first and last MiB through the validating reader.
func (e *Engine) VerifyReplacement(ctx context.Context, cliID int, jobID string) (VerifyResult, error) {
	if cliID <= 0 || jobID == "" {
		return VerifyResult{}, &ReplacementError{"invalid_request", "cli_debrid_id and info_hash are required"}
	}
	j, res, err := e.Store.Full(jobID) // full article check needs the maps
	if err != nil || (j.Status == store.Ready && res == nil) {
		return VerifyResult{Status: "unknown", Reason: "replacement_not_ready"}, nil
	}
	switch j.Status {
	case store.Failed:
		if j.Retryable {
			return VerifyResult{Status: "unknown", Reason: "import_inconclusive"}, nil
		}
		return VerifyResult{Status: "broken", Reason: "import_failed", EntryName: e.folderName(jobID)}, nil
	case store.Ready:
	default:
		return VerifyResult{Status: "unknown", Reason: "replacement_not_ready"}, nil
	}
	f, ok := e.folderOf(jobID)
	if !ok {
		return VerifyResult{Status: "unknown", Reason: "replacement_not_ready"}, nil
	}
	entry, ok := pickEntry(f.Entries, j.CLIIDs, cliID)
	if !ok {
		return VerifyResult{Status: "unknown", Reason: "replacement_not_ready"}, nil
	}
	out := VerifyResult{EntryName: f.Name, FileName: entry.Name}
	if !isMedia(entry.Name) {
		return VerifyResult{}, &ReplacementError{"unsupported_media", "exact NZB media is required"}
	}

	data, err := e.Store.NZB(jobID)
	if err != nil {
		return VerifyResult{}, err
	}
	parsed, err := nzb.Parse(bytes.NewReader(data))
	if err != nil {
		return VerifyResult{}, err
	}
	one := &job.Result{Sources: res.Sources, Entries: []job.Entry{entry}}
	// A sample, like cli_mount's verify (its availability sample percent):
	// every article of an episode (~5000 STATs) took ~78 s and cli_debrid
	// gives up at 75 s, so replacements were re-verified from zero forever.
	rep, err := health.Check(ctx, e.Client, parsed, one, healthOptions(e.cfg.HealthSample, false))
	if err != nil {
		return VerifyResult{}, err
	}
	switch rep.Status {
	case health.Broken:
		out.Status, out.Reason = "broken", "usenet_segment_missing"
		return out, nil
	case health.Unknown:
		out.Status, out.Reason = "unknown", "provider_check_inconclusive"
		return out, nil
	}
	files, err := e.Files(jobID)
	if err != nil {
		return VerifyResult{}, err
	}
	r := files.Entry(entry)
	for _, off := range []int64{0, max(0, entry.Size-1<<20)} {
		buf := make([]byte, min(int64(1<<20), entry.Size))
		if _, err := r.ReadAtCtx(ctx, nntp.Live, buf, off); err != nil && !errors.Is(err, io.EOF) {
			if nntp.IsNotFound(err) || errors.Is(err, stream.ErrLayout) {
				out.Status, out.Reason = "broken", "usenet_segment_missing"
				return out, nil
			}
			out.Status, out.Reason = "unknown", "read_inconclusive"
			return out, nil
		}
	}
	// cli_mount verifies a replacement with its container header and
	// ffprobe (always, not only with media_probe_usenet on).
	head := make([]byte, job.MediaHeaderLen)
	if entry.Size >= job.MediaHeaderLen {
		if _, err := r.ReadAtCtx(ctx, nntp.Live, head, 0); err == nil && !job.MediaHeaderValid(entry.Name, head) {
			out.Status, out.Reason = "broken", ReasonHeaderInvalid
			return out, nil
		}
	}
	switch p := e.prober.probe(ctx, jobID, entry); {
	case p.state == health.Broken:
		out.Status, out.Reason = "broken", p.reason
		return out, nil
	case p.state == health.Healthy, p.reason == reasonProbeUnavailble && !ffprobeInstalled(e.cfg.FFprobe):
		// No ffprobe on this machine (e.g. Windows without it): the reads
		// above are all the proof there is, as before.
	default:
		out.Status, out.Reason = "unknown", p.reason
		return out, nil
	}
	out.Status = "healthy"
	return out, nil
}

func ffprobeInstalled(bin string) bool {
	if bin == "" {
		bin = "ffprobe"
	}
	_, err := exec.LookPath(bin)
	return err == nil
}

// pickEntry finds the entry registered for cliID, else the only media
// entry of the job.
func pickEntry(entries []job.Entry, ids map[string]int, cliID int) (job.Entry, bool) {
	for _, en := range entries {
		if ids[en.Name] == cliID {
			return en, true
		}
	}
	var media []job.Entry
	for _, en := range entries {
		if isMedia(en.Name) {
			media = append(media, en)
		}
	}
	if len(media) == 1 {
		return media[0], true
	}
	return job.Entry{}, false
}

// AckRequest identifies an old broken file whose item has been replaced.
type AckRequest struct {
	EntryName   string `json:"entry_name"`
	FileName    string `json:"file_name"`
	InfoHash    string `json:"info_hash"`
	CliDebridID int    `json:"cli_debrid_id"`
	Reason      string `json:"reason"`
}

// AckResult is the cleanup outcome.
type AckResult struct {
	Status       string `json:"status"` // removed, already_removed
	EntryDeleted bool   `json:"entry_deleted"`
}

// AckReplacement removes exactly one old file: it is hidden from the
// mount and its broken record cleared; the job is deleted only when no
// visible file is left (other episodes of a pack stay).
func (e *Engine) AckReplacement(req AckRequest) (AckResult, error) {
	req.EntryName, req.FileName, req.InfoHash = strings.TrimSpace(req.EntryName), strings.TrimSpace(req.FileName), strings.TrimSpace(req.InfoHash)
	if req.FileName == "" || req.InfoHash == "" || req.CliDebridID <= 0 {
		return AckResult{}, &ReplacementError{"invalid_request", "exact replacement identifiers are required"}
	}
	j, res, err := e.Store.Get(req.InfoHash)
	if err != nil {
		return AckResult{Status: "already_removed", EntryDeleted: true}, nil
	}
	if res == nil || contains(j.Hidden, req.FileName) {
		return AckResult{Status: "already_removed"}, nil
	}
	known := false
	for _, en := range uniqueEntries(res.Entries) {
		if en.Name == req.FileName {
			known = true
		}
	}
	if !known {
		return AckResult{Status: "already_removed"}, nil
	}
	if id, ok := j.CLIIDs[req.FileName]; ok && id != 0 && id != req.CliDebridID {
		return AckResult{}, &ReplacementError{"stale_target", "mounted registration changed"}
	}
	gone, err := e.hideFile(req.InfoHash, req.FileName, false)
	if err != nil {
		return AckResult{}, err
	}
	return AckResult{Status: "removed", EntryDeleted: gone}, nil
}

// hideFile takes one file off the mount and clears its broken record. A job
// with no visible file left is deleted, and gone is true.
//
// removed: someone deleted the file from the mount. A debrid job with such
// files stays even with nothing left to show: its torrent is still on the account, and
// the account sync would add a deleted job again.
func (e *Engine) hideFile(id, name string, removed bool) (gone bool, err error) {
	j, err := e.Store.Update(id, func(j *store.Job) {
		if !contains(j.Hidden, name) {
			j.Hidden = append(j.Hidden[:len(j.Hidden):len(j.Hidden)], name)
		}
		if removed && !contains(j.Removed, name) {
			j.Removed = append(j.Removed[:len(j.Removed):len(j.Removed)], name)
		}
		if j.Health != nil {
			keep := j.Health.Broken[:0:0]
			for _, b := range j.Health.Broken {
				if b.Name != name {
					keep = append(keep, b)
				}
			}
			h := *j.Health
			h.Broken = keep
			if len(keep) == 0 && h.Status == health.Broken {
				h.Status = "unknown"
			}
			j.Health = &h
		}
	})
	if err != nil {
		return false, err
	}
	e.rebuildTree()
	if _, ok := e.folderOf(id); ok || (len(j.Removed) > 0 && j.Protocol == ProtocolDebrid) {
		return false, nil
	}
	if err := e.Delete(id); err != nil && !errors.Is(err, store.ErrNotFound) {
		return false, err
	}
	return true, nil
}

// ErrDeleteOff: the mount doesn't take deletes of streamed files.
var ErrDeleteOff = errors.New("engine: files can't be deleted from this mount")

// RemoveFile deletes one streamed file from the mount. The other files of
// its job stay, and so does the torrent on the debrid account.
func (e *Engine) RemoveFile(id string, en job.Entry) error {
	if !e.cfg.AllowDelete {
		return ErrDeleteOff
	}
	name := en.Name
	if en.RealName != "" {
		name = en.RealName // Hidden holds names from before the extras rename
	}
	gone, err := e.hideFile(id, name, true)
	if err != nil {
		return err
	}
	e.log.Info("file deleted from the mount", "job", id, "file", name, "job_deleted", gone)
	return nil
}

// RestoreFiles puts files deleted with RemoveFile back on the mount, because
// cli_debrid picked them again. Files hidden by a repair stay hidden.
func (e *Engine) RestoreFiles(id string, names []string) (int, error) {
	j, _, err := e.Store.Get(id)
	if err != nil {
		return 0, err
	}
	back := func(name string) bool {
		return contains(j.Removed, name) && slices.ContainsFunc(names, func(n string) bool { return strings.EqualFold(n, name) })
	}
	if !slices.ContainsFunc(j.Removed, back) {
		return 0, nil
	}
	n := 0
	_, err = e.Store.Update(id, func(s *store.Job) {
		drop := func(list []string) (keep []string) {
			for _, x := range list {
				if !back(x) {
					keep = append(keep, x)
				}
			}
			return keep
		}
		was := len(s.Removed)
		s.Hidden, s.Removed = drop(s.Hidden), drop(s.Removed)
		n = was - len(s.Removed)
	})
	if err != nil {
		return 0, err
	}
	e.rebuildTree()
	e.log.Info("deleted files are back on the mount", "job", id, "files", n)
	return n, nil
}

// folderOf returns a job's folder in the tree.
func (e *Engine) folderOf(id string) (*Folder, bool) {
	e.treeMu.RLock()
	defer e.treeMu.RUnlock()
	for _, f := range e.tree[AllFolder] {
		if f.JobID == id {
			return f, true
		}
	}
	return nil, false
}

func (e *Engine) folderName(id string) string {
	if f, ok := e.folderOf(id); ok {
		return f.Name
	}
	return ""
}

func contains(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}
