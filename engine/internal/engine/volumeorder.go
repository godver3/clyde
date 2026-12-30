package engine

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/godver3/cli_debrid/engine/internal/archive"
	"github.com/godver3/cli_debrid/engine/internal/job"
	"github.com/godver3/cli_debrid/engine/internal/nntp"
	"github.com/godver3/cli_debrid/engine/internal/nzb"
	"github.com/godver3/cli_debrid/engine/internal/store"
	"github.com/godver3/cli_debrid/engine/internal/stream"
)

// Volume order check for jobs migrated from cli_mount.
//
// Before October 2026 cli_mount could join the volumes of a RAR set with
// scrambled names in the wrong order. Every article exists, so health checks
// pass, but the film jumps back and forth at the swapped volumes. The
// migration copied cli_mount's segment maps as they were, wrong order
// included. The original RAR set isn't kept, but each volume's first article
// still says which volume it is: in the RAR5 main header, or in the yEnc name.
//
// The check reads that one article per volume. A fix rewrites job.nzb and
// maps.bin (volumes in order, plus the wrongly cut ends that came with the
// wrong order); it downloads nothing.

// Volume order results for one file.
const (
	VolumesOK         = "ok"
	VolumesSwapped    = "swapped"    // every volume is there, in the wrong order: fixable
	VolumesIncomplete = "incomplete" // the RAR header says the file is bigger: data is missing
	VolumesUnknown    = "unknown"    // the volumes can't be told apart
	VolumesFixed      = "fixed"
	VolumesReplacing  = "replacing" // handed to cli_debrid's repair
)

var (
	ErrVolumeBusy     = errors.New("the file is being played; try again when it is closed")
	ErrVolumeNotFixed = errors.New("nothing to fix for this file")
	ErrVolumeChanged  = errors.New("the job changed since it was checked; check it again")
	errVolumeNumbers  = errors.New("volumes have no readable numbers")
)

const (
	volumeCheckRate    = 10 << 20         // bytes per second
	volumeCheckWorkers = 4                // articles at once
	volumeCheckQuiet   = 30 * time.Second // wait until no file was read for this long
	volumeStateFile    = "volume_order.json"
	volumeBackupDir    = "volume_order_backup"
	volumePending      = "pending" // marks a backup whose fix hasn't finished
)

// VolumeFile is the check's result for one file (only files that need
// attention are listed).
type VolumeFile struct {
	JobID   string `json:"job_id"`
	Folder  string `json:"folder"`
	File    string `json:"file"`
	Status  string `json:"status"`
	Reason  string `json:"reason,omitempty"`
	Volumes int    `json:"volumes,omitempty"`
	Moved   int    `json:"moved,omitempty"`
	Source  int    `json:"source"`
	// Order is the new order as pairs of map segments [from, to); Sum ties it to the job
	// files it was worked out from.
	Order []int  `json:"order,omitempty"`
	Sum   string `json:"sum,omitempty"`
	// Dropped articles were used twice; Tail gives articles their full length.
	Dropped int           `json:"dropped,omitempty"`
	Tail    map[int]int64 `json:"tail,omitempty"`
	// CutEnd is only set in API answers (onlyCutEnd).
	CutEnd bool `json:"cut_end,omitempty"`
}

// onlyCutEnd reports whether every volume was in its place and only the file's last
// article is cut short. That is most often what lies after the video, so the
// file plays; the page shouldn't call it "wrong order".
func (f VolumeFile) onlyCutEnd() bool {
	if f.Moved > 0 || f.Dropped > 0 || len(f.Tail) != 1 || len(f.Order) == 0 {
		return false
	}
	_, ok := f.Tail[f.Order[len(f.Order)-1]-1]
	return ok
}

// VolumeRun is the state of the check.
type VolumeRun struct {
	Status    string    `json:"status"` // idle, running, stopped, completed
	Paused    bool      `json:"paused"` // waiting for playback to end
	Total     int       `json:"total"`
	Done      int       `json:"done"`
	Bytes     int64     `json:"bytes"`
	StartedAt time.Time `json:"started_at,omitempty"`
	EndedAt   time.Time `json:"ended_at,omitempty"`
}

// VolumeStatus is what the API reports.
type VolumeStatus struct {
	Run      VolumeRun      `json:"run"`
	Migrated int            `json:"migrated"` // jobs the check covers
	Checked  int            `json:"checked"`
	Estimate int64          `json:"estimate_bytes"` // download left for the unchecked jobs
	Counts   map[string]int `json:"counts"`
	Files    []VolumeFile   `json:"files"`
}

type volumeState struct {
	Run     VolumeRun               `json:"run"`
	Checked map[string]bool         `json:"checked"`
	Files   map[string][]VolumeFile `json:"files"` // job id -> files needing attention
}

type volumeChecker struct {
	fixMu  sync.Mutex // one fix or undo at a time
	mu     sync.Mutex
	st     volumeState
	probes map[string]int64 // job id -> bytes its check downloads
	cancel context.CancelFunc
	rev    sync.Map // job id -> uint64, bumped when a job's bytes move
}

// ---- working out one file's order -----------------------------------------

// volumeStarts returns the segments that begin a volume: a volume's header is
// skipped in its first article, and the article before it is usually short.
func volumeStarts(segs []stream.MapSeg) []int {
	var full int64
	for _, s := range segs {
		full = max(full, s.DataStart+s.Len)
	}
	out := []int{0}
	for i := 1; i < len(segs); i++ {
		if segs[i].DataStart > 0 || segs[i-1].DataStart+segs[i-1].Len < full {
			out = append(out, i)
		}
	}
	return out
}

// articleFunc reads one article (decoded) at background priority.
type articleFunc func(ctx context.Context, id string) ([]byte, nntp.Meta, error)

var (
	rePartVolume = regexp.MustCompile(`(?i)\.part0*(\d+)\.rar$`)
	reOldVolume  = regexp.MustCompile(`(?i)\.([r-z])(\d{2})$`)
)

// nameVolume is the 0-based volume number in a RAR volume's name, -1 if none.
func nameVolume(name string) int {
	if m := rePartVolume.FindStringSubmatch(name); m != nil {
		n, err := strconv.Atoi(m[1])
		if err != nil {
			return -1
		}
		return n - 1
	}
	if m := reOldVolume.FindStringSubmatch(name); m != nil {
		n, _ := strconv.Atoi(m[2])
		return int(strings.ToLower(m[1])[0]-'r')*100 + n + 1
	}
	if strings.HasSuffix(strings.ToLower(name), ".rar") {
		return 0
	}
	return -1
}

type volumeBlock struct {
	from, to int   // segments [from, to)
	header   int   // number from the RAR header, -1 if unknown
	name     int   // number from the yEnc name, -1 if unknown
	have     int64 // bytes of the file the map takes from this volume
	want     int64 // bytes of the file the RAR header says it holds, -1 if unknown
	partial  bool  // the first block, begun inside a volume shared with another file
	first    nntp.Meta
	last     nntp.Meta
}

type volumeOrder struct {
	status, reason string
	blocks         []volumeBlock
	moved          int
	// The fix, in segment indexes of the map: [from, to) pairs in their new
	// order, segments left out, and new lengths.
	order   []int
	dropped int
	tail    map[int]int64
}

func (o volumeOrder) is(status, reason string) volumeOrder {
	o.status, o.reason = status, reason
	return o
}

// strayPieces finds articles the map uses twice. When a set's last volume was
// sorted too early, cli_mount also cut the volumes at the wrong length and
// filled the difference with the start of the next one: a short second use of
// its first article.
func strayPieces(ids []string, segs []stream.MapSeg) map[int]bool {
	stray := map[int]bool{}
	best := make(map[string]int, len(ids))
	for i, id := range ids {
		k, dup := best[id]
		switch {
		case !dup:
			best[id] = i
		case segs[i].Len > segs[k].Len:
			stray[k], best[id] = true, i
		default:
			stray[i] = true
		}
	}
	return stray
}

// checkVolumeOrder reads the first article of each volume of one mapped file.
// Only errors worth retrying are returned; everything else is a result.
func checkVolumeOrder(ctx context.Context, fetch articleFunc, allIDs []string, all []stream.MapSeg, member string) (volumeOrder, error) {
	var out volumeOrder
	if len(allIDs) != len(all) || len(all) == 0 {
		return out.is(VolumesUnknown, "article list and map differ"), nil
	}
	stray := strayPieces(allIDs, all)
	var at []int // index in the map of each segment that is kept
	var ids []string
	var segs []stream.MapSeg
	for i, s := range all {
		if !stray[i] {
			at, ids, segs = append(at, i), append(ids, allIDs[i]), append(segs, s)
		}
	}
	starts := volumeStarts(segs)
	if len(starts) == 1 && len(stray) == 0 {
		return out.is(VolumesOK, ""), nil // posted whole, or one volume
	}
	if len(starts) > max(4, len(segs)/4) {
		return out.is(VolumesUnknown, "volume edges can't be told from the map"), nil
	}
	type probe struct {
		meta nntp.Meta
		info *archive.VolumeInfo
		err  error
	}
	probes := make([]probe, len(starts))
	sem := make(chan struct{}, volumeCheckWorkers)
	var wg sync.WaitGroup
	for i, s := range starts {
		wg.Add(1)
		go func() {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			body, meta, err := fetch(ctx, ids[s])
			probes[i] = probe{meta: meta, err: err}
			if err == nil {
				// The article is only the start of the volume, but the headers
				// are there. Encrypted headers fail; the name may still do.
				probes[i].info, _ = archive.ParseVolume(bytes.NewReader(body), int64(len(body)))
			}
		}()
	}
	wg.Wait()
	var unpacked int64
	encrypted := false
	for i, p := range probes {
		if p.err != nil {
			if nntp.IsNotFound(p.err) || errors.Is(p.err, nntp.ErrMismatch) {
				return out.is(VolumesUnknown, "an article is missing; the health check covers it"), nil
			}
			return out, p.err
		}
		to := len(segs)
		if i+1 < len(starts) {
			to = starts[i+1]
		}
		b := volumeBlock{from: starts[i], to: to, header: -1, want: -1, name: nameVolume(p.meta.FileName), first: p.meta, last: p.meta}
		if p.meta.Part > 1 {
			// Not a volume's first article: more of the volume before it, or
			// (first block) a file that begins inside a shared volume.
			if n := len(out.blocks); n > 0 {
				prev := &out.blocks[n-1]
				if prev.last.FileName == p.meta.FileName && prev.last.FileSize == p.meta.FileSize &&
					prev.last.Part+int64(prev.to-starts[i-1]) == p.meta.Part {
					prev.to, prev.last = to, p.meta
					continue
				}
				return out.is(VolumesUnknown, "a volume starts in the middle"), nil
			}
			b.partial = true
		}
		if p.info != nil {
			b.header = p.info.Number
			for _, part := range p.info.Parts {
				if !part.Dir && (part.Name == member || filepath.Base(part.Name) == member ||
					len(p.info.Parts) == 1) { // the only file in there: renamed on import
					unpacked, b.want = max(unpacked, part.Unpacked), part.Length
					encrypted = encrypted || part.Encrypted
				}
			}
		}
		out.blocks = append(out.blocks, b)
	}
	// Proven: the volumes' headers add up to the whole file, so nothing is
	// missing and each volume's share is known.
	var size, wanted int64
	known := true
	for i := range out.blocks {
		b := &out.blocks[i]
		for _, s := range segs[b.from:b.to] {
			b.have += s.Len
		}
		if i == 0 && b.partial {
			b.want = b.have // no header; the sum below still has to come out right
		}
		size, wanted, known = size+b.have, wanted+b.want, known && b.want >= 0
	}
	proven := known && (wanted == unpacked || encrypted && wanted > unpacked && wanted-unpacked < 16)
	if !proven && unpacked > size {
		return out.is(VolumesIncomplete, fmt.Sprintf("the RAR header says %d bytes, the file has %d", unpacked, size)), nil
	}
	if len(stray) > 0 && !proven {
		return out.is(VolumesUnknown, "articles used twice, and the RAR headers don't add up"), nil
	}
	if proven {
		for _, b := range out.blocks {
			if b.have == b.want {
				continue
			}
			// The volume's last article was cut at the wrong place. Its full
			// length has to exist: every article mapped, inside the volume.
			last := b.to - 1
			n := segs[last].Len + b.want - b.have
			if encrypted || n <= 0 || int64(b.to-b.from) != b.first.Total ||
				segs[b.from].DataStart+b.want > b.first.FileSize || segs[last].DataStart+n > b.first.PartSize {
				return out.is(VolumesUnknown, "a volume's share of the file doesn't match its header"), nil
			}
			if out.tail == nil {
				out.tail = map[int]int64{}
			}
			out.tail[at[last]] = n
		}
	}
	if len(out.blocks) < 2 && len(stray) == 0 && out.tail == nil {
		return out.is(VolumesOK, ""), nil
	}
	num, err := blockNumbers(out.blocks)
	if err != nil {
		return out.is(VolumesUnknown, err.Error()), nil
	}
	seen := map[int]bool{}
	sorted := true
	for i, n := range num {
		if seen[n] {
			return out.is(VolumesUnknown, fmt.Sprintf("volume %d is there twice", n+1)), nil
		}
		seen[n] = true
		sorted = sorted && (i == 0 || num[i-1] < n)
	}
	if sorted && len(stray) == 0 && out.tail == nil {
		return out.is(VolumesOK, ""), nil
	}
	order := make([]int, len(num))
	for i := range order {
		order[i] = i
	}
	sort.Slice(order, func(a, b int) bool { return num[order[a]] < num[order[b]] })
	if !proven {
		// A skipped number is harmless when the headers prove the size (posters
		// do skip numbers); without that only a full run of numbers will do,
		// and every volume but the first and last must carry the same amount
		// of data (headers differ by a few bytes).
		if num[order[len(order)-1]]-num[order[0]] != len(num)-1 {
			return out.is(VolumesUnknown, "volume numbers have gaps"), nil
		}
		for i := 2; i < len(order)-1; i++ {
			if d := out.blocks[order[i]].have - out.blocks[order[1]].have; d > 256 || d < -256 {
				return out.is(VolumesUnknown, "volumes differ in size"), nil
			}
		}
	}
	for i, k := range order {
		if i != k {
			out.moved++
		}
		for x := out.blocks[k].from; x < out.blocks[k].to; x++ {
			if n := len(out.order); n > 0 && x > out.blocks[k].from && out.order[n-1] == at[x] {
				out.order[n-1]++
			} else {
				out.order = append(out.order, at[x], at[x]+1)
			}
		}
	}
	out.dropped = len(stray)
	return out.is(VolumesSwapped, ""), nil
}

// blockNumbers numbers every block from one source: RAR headers when all have
// one, else yEnc names. A first block that begins inside a shared volume has
// no header; it stays first.
func blockNumbers(blocks []volumeBlock) ([]int, error) {
	for _, of := range []func(volumeBlock) int{
		func(b volumeBlock) int { return b.header }, func(b volumeBlock) int { return b.name }} {
		out := make([]int, len(blocks))
		ok := true
		for i, b := range blocks {
			out[i] = of(b)
			if out[i] < 0 && i == 0 && b.partial {
				continue // stays -1: before every numbered volume
			}
			ok = ok && out[i] >= 0
		}
		if ok {
			return out, nil
		}
	}
	return nil, errVolumeNumbers
}

// ---- the background check --------------------------------------------------

func (e *Engine) volumePath() string { return filepath.Join(e.cfg.DataDir, volumeStateFile) }

// openVolumeState loads saved results, undoes a fix a crash cut short, and
// resumes a check that was running.
func (e *Engine) openVolumeState() {
	v := &e.volumes
	if b, err := os.ReadFile(e.volumePath()); err == nil {
		if err := json.Unmarshal(b, &v.st); err != nil {
			e.log.Warn("volume order results unreadable; starting over", "err", err)
			v.st = volumeState{}
		}
	}
	if v.st.Checked == nil {
		v.st.Checked = map[string]bool{}
	}
	if v.st.Files == nil {
		v.st.Files = map[string][]VolumeFile{}
	}
	if v.st.Run.Status == "" {
		v.st.Run.Status = "idle"
	}
	dirs, _ := os.ReadDir(filepath.Join(e.cfg.DataDir, volumeBackupDir))
	for _, d := range dirs {
		if _, err := os.Stat(e.volumeBackup(d.Name(), volumePending)); err == nil {
			if err := e.restoreVolumes(d.Name()); err != nil {
				e.log.Warn("undoing an unfinished volume fix failed", "job", d.Name(), "err", err)
			} else {
				e.log.Info("undid an unfinished volume fix", "job", d.Name())
			}
		}
	}
	if v.st.Run.Status == "running" {
		v.st.Run.Status = "stopped"
		e.StartVolumeCheck(false)
	}
}

// saveVolumes writes the results; v.mu is held.
func (e *Engine) saveVolumes() {
	b, err := json.Marshal(e.volumes.st)
	if err == nil {
		err = store.WriteFile(e.volumePath(), b)
	}
	if err != nil {
		e.log.Warn("saving volume order results", "err", err)
	}
}

// migratedJobs lists ready jobs that read through a segment map.
func (e *Engine) migratedJobs() []string {
	var ids []string
	for _, j := range e.Store.List() {
		if _, res, err := e.Store.Get(j.ID); err == nil && j.Status == store.Ready && res != nil && res.MapsFile {
			ids = append(ids, j.ID)
		}
	}
	return ids
}

// VolumeCheckStatus reports the check and the files needing attention. With
// estimate it also works out what is left to download (reads every map once).
func (e *Engine) VolumeCheckStatus(estimate bool) VolumeStatus {
	ids := e.migratedJobs()
	v := &e.volumes
	if estimate {
		e.measureVolumes(ids)
	}
	v.mu.Lock()
	defer v.mu.Unlock()
	out := VolumeStatus{Run: v.st.Run, Migrated: len(ids), Counts: map[string]int{}, Files: []VolumeFile{}}
	for _, id := range ids {
		if v.st.Checked[id] {
			out.Checked++
		} else {
			out.Estimate += v.probes[id]
		}
		for _, f := range v.st.Files[id] {
			out.Counts[f.Status]++
			f.CutEnd = f.onlyCutEnd()
			f.Order, f.Sum, f.Tail = nil, "", nil
			f.Folder = filepath.Base(e.FolderPath(id))
			out.Files = append(out.Files, f)
		}
	}
	sort.Slice(out.Files, func(a, b int) bool {
		if out.Files[a].Folder != out.Files[b].Folder {
			return out.Files[a].Folder < out.Files[b].Folder
		}
		return out.Files[a].File < out.Files[b].File
	})
	return out
}

func (e *Engine) measureVolumes(ids []string) {
	v := &e.volumes
	for _, id := range ids {
		v.mu.Lock()
		_, known := v.probes[id]
		known = known || v.st.Checked[id]
		v.mu.Unlock()
		if known || e.ctx.Err() != nil {
			continue
		}
		var n int64
		if _, res, err := e.Store.Full(id); err == nil && res != nil {
			for _, s := range res.Sources {
				if st := volumeStarts(s.Map); len(s.Map) > 0 && len(st) > 1 {
					n += int64(len(st)) * s.Map[len(s.Map)/2].Len
				}
			}
		}
		v.mu.Lock()
		if v.probes == nil {
			v.probes = map[string]int64{}
		}
		v.probes[id] = n
		v.mu.Unlock()
	}
}

// StartVolumeCheck checks every migrated job not checked yet (all of them
// with again). One run at a time.
func (e *Engine) StartVolumeCheck(again bool) VolumeRun {
	ids := e.migratedJobs()
	v := &e.volumes
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.st.Run.Status == "running" {
		return v.st.Run
	}
	if again {
		v.st.Checked = map[string]bool{}
	}
	var todo []string
	for _, id := range ids {
		if !v.st.Checked[id] {
			todo = append(todo, id)
		}
	}
	ctx, cancel := context.WithCancel(e.ctx)
	v.cancel = cancel
	v.st.Run = VolumeRun{Status: "running", Total: len(todo), StartedAt: time.Now()}
	e.saveVolumes()
	e.wg.Add(1)
	go func() {
		defer e.wg.Done()
		defer cancel()
		e.runVolumeCheck(ctx, todo)
	}()
	return v.st.Run
}

// StopVolumeCheck stops a running check; the next start carries on.
func (e *Engine) StopVolumeCheck() bool {
	v := &e.volumes
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.st.Run.Status != "running" || v.cancel == nil {
		return false
	}
	v.cancel()
	return true
}

func (e *Engine) runVolumeCheck(ctx context.Context, todo []string) {
	v := &e.volumes
	lim := &byteRate{perSec: volumeCheckRate}
	fetch := func(ctx context.Context, id string) ([]byte, nntp.Meta, error) {
		e.waitQuiet(ctx)
		if err := ctx.Err(); err != nil {
			return nil, nntp.Meta{}, err
		}
		b, m, err := e.Client.Body(ctx, nntp.Prefetch, id)
		v.mu.Lock()
		v.st.Run.Bytes += int64(len(b))
		v.mu.Unlock()
		lim.wait(ctx, len(b))
		return b, m, err
	}
	failed := 0
	for i, id := range todo {
		if ctx.Err() != nil {
			break
		}
		files, err := e.checkJobVolumes(ctx, fetch, id)
		if ctx.Err() != nil {
			break
		}
		v.mu.Lock()
		if err == nil {
			failed = 0
			v.st.Checked[id] = true
			delete(v.st.Files, id)
			if len(files) > 0 {
				v.st.Files[id] = files
			}
		} else if !errors.Is(err, store.ErrNotFound) {
			failed++
			e.log.Warn("volume order check failed; it is tried again next run", "job", id, "err", err)
		}
		v.st.Run.Done++
		if i%20 == 19 {
			e.saveVolumes()
		}
		v.mu.Unlock()
		if failed >= 20 {
			e.log.Warn("volume order check stopped: the usenet servers keep failing")
			break
		}
	}
	v.mu.Lock()
	defer v.mu.Unlock()
	v.st.Run.EndedAt, v.st.Run.Paused = time.Now(), false
	switch {
	case e.ctx.Err() != nil:
		v.st.Run.Status = "running" // engine shutting down: resumed on start
	case ctx.Err() != nil || failed >= 20:
		v.st.Run.Status = "stopped"
	default:
		v.st.Run.Status = "completed"
	}
	e.saveVolumes()
	e.log.Info("volume order check", "status", v.st.Run.Status, "jobs", v.st.Run.Done, "of", v.st.Run.Total)
}

// waitQuiet waits while something is playing.
func (e *Engine) waitQuiet(ctx context.Context) {
	set := func(p bool) {
		e.volumes.mu.Lock()
		e.volumes.st.Run.Paused = p
		e.volumes.mu.Unlock()
	}
	paused := false
	for ctx.Err() == nil {
		busy := false
		for _, s := range e.Streams() {
			busy = busy || time.Since(s.LastRead) < volumeCheckQuiet
		}
		if !busy {
			break
		}
		if !paused {
			paused = true
			set(true)
		}
		select {
		case <-ctx.Done():
		case <-time.After(2 * time.Second):
		}
	}
	if paused {
		set(false)
	}
}

// byteRate spaces out downloads to a byte rate.
type byteRate struct {
	perSec int64
	mu     sync.Mutex
	next   time.Time
}

func (r *byteRate) wait(ctx context.Context, n int) {
	r.mu.Lock()
	if now := time.Now(); r.next.Before(now) {
		r.next = now
	}
	r.next = r.next.Add(time.Duration(int64(n) * int64(time.Second) / r.perSec))
	d := time.Until(r.next)
	r.mu.Unlock()
	select {
	case <-ctx.Done():
	case <-time.After(d):
	}
}

// checkJobVolumes returns the job's files that need attention.
func (e *Engine) checkJobVolumes(ctx context.Context, fetch articleFunc, id string) ([]VolumeFile, error) {
	_, res, err := e.Store.Full(id)
	if err != nil || res == nil {
		if errors.Is(err, store.ErrNotFound) {
			return nil, err
		}
		return nil, nil // unreadable map: the health check reports it
	}
	data, err := e.Store.NZB(id)
	if err != nil {
		return nil, err
	}
	parsed, err := nzb.Parse(bytes.NewReader(data))
	if err != nil {
		return nil, nil
	}
	sum := volumeSum(data, res)
	var out []VolumeFile
	for i, s := range res.Sources {
		if len(s.Map) == 0 || s.NZBIndex >= len(parsed.Files) {
			continue
		}
		o, err := checkVolumeOrder(ctx, fetch, articleIDs(parsed.Files[s.NZBIndex]), s.Map, s.Name)
		if err != nil {
			return nil, err
		}
		if o.status == VolumesOK {
			continue
		}
		f := VolumeFile{JobID: id, File: s.Name, Status: o.status, Reason: o.reason, Volumes: len(o.blocks), Moved: o.moved, Source: i}
		if o.status == VolumesSwapped {
			f.Sum, f.Order, f.Dropped, f.Tail = sum, o.order, o.dropped, o.tail // a fix needs no download
		}
		out = append(out, f)
	}
	return out, nil
}

func articleIDs(f nzb.File) []string {
	ids := make([]string, len(f.Segments))
	for _, s := range f.Segments {
		if s.Number >= 1 && s.Number <= len(ids) {
			ids[s.Number-1] = s.ID
		}
	}
	return ids
}

func volumeSum(nzbData []byte, res *job.Result) string {
	h := sha256.New()
	h.Write(nzbData)
	for _, s := range res.Sources {
		fmt.Fprintln(h, s.NZBIndex, s.Map)
	}
	return hex.EncodeToString(h.Sum(nil)[:12])
}

// ---- fixing ----------------------------------------------------------------

func (e *Engine) volumeBackup(id, name string) string {
	return filepath.Join(e.cfg.DataDir, volumeBackupDir, id, name)
}

// FixVolumes puts a job's swapped volumes in order. The job's NZB and map are
// kept in volume_order_backup until UndoVolumes.
func (e *Engine) FixVolumes(id string) error {
	v := &e.volumes
	v.fixMu.Lock()
	defer v.fixMu.Unlock()
	v.mu.Lock()
	files := append([]VolumeFile(nil), v.st.Files[id]...)
	v.mu.Unlock()
	_, res, err := e.Store.Full(id)
	if err != nil {
		return err
	}
	data, err := e.Store.NZB(id)
	if err != nil {
		return err
	}
	sum := volumeSum(data, res)
	next := *res
	next.Sources = append([]job.Source(nil), res.Sources...)
	next.Entries = append([]job.Entry(nil), res.Entries...)
	moves := map[int][]int{} // nzb file index -> old segment index per position
	for _, f := range files {
		if f.Status != VolumesSwapped {
			continue
		}
		if f.Sum != sum || f.Source >= len(next.Sources) {
			return ErrVolumeChanged
		}
		src := next.Sources[f.Source]
		segs, from, size, err := fixMap(src.Map, f)
		if err != nil {
			return err
		}
		src.Map = segs
		if src.Encryption == nil && size != src.Layout.Size {
			if err := resizeEntry(&next, f.Source, src.Layout.Size, size); err != nil {
				return err
			}
			src.Layout.Size = size
		}
		next.Sources[f.Source] = src
		moves[src.NZBIndex] = from
	}
	if len(moves) == 0 {
		return ErrVolumeNotFixed
	}
	newNZB, err := reorderNZB(data, moves)
	if err != nil {
		return err
	}
	parsed, err := nzb.Parse(bytes.NewReader(newNZB))
	if err != nil {
		return err
	}
	for i := range next.Sources {
		if _, ok := moves[next.Sources[i].NZBIndex]; ok && next.Sources[i].FirstSeg != "" {
			next.Sources[i].FirstSeg = articleIDs(parsed.Files[next.Sources[i].NZBIndex])[0]
		}
	}
	if e.streamJobs()[id] {
		return ErrVolumeBusy
	}
	if err := e.backupVolumes(id); err != nil {
		return fmt.Errorf("backup: %w", err)
	}
	if err := e.Store.ReplaceMapped(id, newNZB, &next); err != nil {
		if rerr := e.restoreVolumes(id); rerr != nil {
			e.log.Error("volume fix failed and could not be undone", "job", id, "err", rerr)
		}
		return err
	}
	_ = os.Remove(e.volumeBackup(id, volumePending))
	e.volumesMoved(id, VolumesSwapped, VolumesFixed)
	e.log.Info("volumes put in order", "job", id, "files", len(moves))
	return nil
}

// resizeEntry gives the file read from a source its new size.
func resizeEntry(res *job.Result, source int, old, size int64) error {
	for i, en := range res.Entries {
		if len(en.Pieces) == 1 && en.Pieces[0] == (job.Piece{Source: source, Length: old}) && en.Size == old && len(en.Prefix) == 0 {
			res.Entries[i].Size = size
			res.Entries[i].Pieces = []job.Piece{{Source: source, Length: size}}
			return nil
		}
	}
	return ErrVolumeChanged
}

// UndoVolumes puts a fixed job back as it was before FixVolumes.
func (e *Engine) UndoVolumes(id string) error {
	e.volumes.fixMu.Lock()
	defer e.volumes.fixMu.Unlock()
	if !store.ValidID(id) {
		return store.ErrNotFound
	}
	if e.streamJobs()[id] {
		return ErrVolumeBusy
	}
	if err := e.restoreVolumes(id); err != nil {
		return err
	}
	e.volumesMoved(id, VolumesFixed, VolumesSwapped)
	return nil
}

// volumesMoved makes readers and the kernel cache drop the old bytes.
func (e *Engine) volumesMoved(id, from, to string) {
	e.mu.Lock()
	if oj := e.open[id]; oj != nil {
		delete(e.open, id)
		go oj.fs.Close()
	}
	e.mu.Unlock()
	n, _ := e.volumes.rev.LoadOrStore(id, uint64(0))
	e.volumes.rev.Store(id, n.(uint64)+1)
	if j, _, err := e.Store.Get(id); err == nil && j.Health != nil {
		_ = e.ClearHealth(id) // checked against the old order
	}
	e.setVolumeStatus(id, from, to)
}

func (e *Engine) setVolumeStatus(id, from, to string) {
	v := &e.volumes
	v.mu.Lock()
	defer v.mu.Unlock()
	for i := range v.st.Files[id] {
		if v.st.Files[id][i].Status == from {
			v.st.Files[id][i].Status = to
		}
	}
	e.saveVolumes()
}

// ContentRevision changes when a job's files got different bytes, which only
// a volume fix (or its undo) does.
func (e *Engine) ContentRevision(id string) uint64 {
	if n, ok := e.volumes.rev.Load(id); ok {
		return n.(uint64)
	}
	return 0
}

// ReplaceVolumes hands files with missing data to cli_debrid's repair.
func (e *Engine) ReplaceVolumes(id string) error {
	v := &e.volumes
	v.mu.Lock()
	files := append([]VolumeFile(nil), v.st.Files[id]...)
	v.mu.Unlock()
	n := 0
	for _, f := range files {
		if f.Status == VolumesIncomplete {
			e.markBroken(id, f.File, ReasonManifestInvalid, "volumes missing: "+f.Reason, "", "playback")
			n++
		}
	}
	if n == 0 {
		return ErrVolumeNotFixed
	}
	e.setVolumeStatus(id, VolumesIncomplete, VolumesReplacing)
	return nil
}

// fixMap lays the map out again as a check worked out. from is the old index
// of each segment.
func fixMap(segs []stream.MapSeg, f VolumeFile) (out []stream.MapSeg, from []int, size int64, err error) {
	seen := make([]bool, len(segs))
	for i := 0; i+1 < len(f.Order); i += 2 {
		for k := f.Order[i]; k < f.Order[i+1]; k++ {
			if k < 0 || k >= len(segs) || seen[k] {
				return nil, nil, 0, ErrVolumeChanged
			}
			seen[k] = true
			s := segs[k]
			if n, ok := f.Tail[k]; ok {
				s.Len = n
			}
			s.Start = size
			size += s.Len
			out, from = append(out, s), append(from, k)
		}
	}
	if len(out)+f.Dropped != len(segs) {
		return nil, nil, 0, ErrVolumeChanged
	}
	_, err = stream.ValidateMap(out)
	return out, from, size, err
}

var (
	reNZBFile    = regexp.MustCompile(`(?s)<file[\s>].*?</file>`)
	reNZBSegment = regexp.MustCompile(`<segment bytes="(\d+)" number="(\d+)">([^<]*)</segment>`)
)

// reorderNZB moves articles inside the files of an NZB written by
// ImportMapped (segments numbered 1..n in document order). The result is
// checked against the moves before it is used.
func reorderNZB(data []byte, moves map[int][]int) ([]byte, error) {
	old, err := nzb.Parse(bytes.NewReader(data))
	if err != nil {
		return nil, err
	}
	fi := -1
	bad := false
	out := reNZBFile.ReplaceAllFunc(data, func(file []byte) []byte {
		fi++
		from, ok := moves[fi]
		if !ok {
			return file
		}
		segs := reNZBSegment.FindAllSubmatch(file, -1)
		if len(segs) < len(from) || len(from) == 0 {
			bad = true
			return file
		}
		at := reNZBSegment.FindAllIndex(file, -1)
		var b bytes.Buffer
		b.Write(file[:at[0][0]])
		for k, old := range from {
			if k > 0 {
				b.WriteString("\n   ")
			}
			fmt.Fprintf(&b, `<segment bytes="%s" number="%d">%s</segment>`, segs[old][1], k+1, segs[old][3])
		}
		b.Write(file[at[len(at)-1][1]:])
		return b.Bytes()
	})
	if bad {
		return nil, ErrVolumeChanged
	}
	now, err := nzb.Parse(bytes.NewReader(out))
	if err != nil || len(now.Files) != len(old.Files) {
		return nil, ErrVolumeChanged
	}
	for i := range old.Files {
		was, is := articleIDs(old.Files[i]), articleIDs(now.Files[i])
		if from, ok := moves[i]; ok && len(is) != len(from) || !ok && len(is) != len(was) {
			return nil, ErrVolumeChanged
		}
		for k := range is {
			want := k
			if from, ok := moves[i]; ok {
				want = from[k]
			}
			if html.UnescapeString(is[k]) != html.UnescapeString(was[want]) {
				return nil, ErrVolumeChanged
			}
		}
	}
	return out, nil
}

var volumeBackupFiles = []string{"job.nzb", "maps.bin", "result.json"}

func (e *Engine) backupVolumes(id string) error {
	if err := os.MkdirAll(e.volumeBackup(id, ""), 0o755); err != nil {
		return err
	}
	for _, name := range volumeBackupFiles {
		b, err := os.ReadFile(filepath.Join(e.cfg.DataDir, "jobs", id, name))
		if err != nil {
			return err
		}
		if err := store.WriteFile(e.volumeBackup(id, name), b); err != nil {
			return err
		}
	}
	return store.WriteFile(e.volumeBackup(id, volumePending), nil)
}

func (e *Engine) restoreVolumes(id string) error {
	for _, name := range volumeBackupFiles {
		if _, err := os.Stat(e.volumeBackup(id, name)); err != nil {
			return ErrVolumeNotFixed
		}
	}
	// The marker stays until everything is back, so a crash here is redone.
	if err := store.WriteFile(e.volumeBackup(id, volumePending), nil); err != nil {
		return err
	}
	data, err := os.ReadFile(e.volumeBackup(id, "job.nzb"))
	if err != nil {
		return err
	}
	res, err := store.ReadMapped(e.volumeBackup(id, ""))
	if err != nil {
		return err
	}
	if err := e.Store.ReplaceMapped(id, data, res); err != nil {
		return err
	}
	return os.RemoveAll(e.volumeBackup(id, ""))
}
