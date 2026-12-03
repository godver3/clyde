package engine

// CD images: a music job posted as one FLAC of the whole disc plus its .cue
// sheet gets a file per track. Each track is a few hundred bytes of its own
// FLAC header (length, title, artist, album, number) followed by the image's
// frames for that track, read from usenet like any other file: nothing is
// re-encoded, downloaded or written. Tracks start and end on FLAC frame
// boundaries (a frame is about a tenth of a second), as audio players cut
// images themselves.

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"path"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/godver3/cli_debrid/engine/internal/job"
	"github.com/godver3/cli_debrid/engine/internal/nntp"
)

// cueSheet is what splitting needs of a .cue file.
type cueSheet struct {
	Performer, Title, Date string
	Files                  []cueFile
}

type cueFile struct {
	Name   string
	Tracks []cueTrack
}

type cueTrack struct {
	N                int
	Title, Performer string
	Start            int64 // INDEX 01, in CD frames (1/75 s)
}

var reCueIndex = regexp.MustCompile(`^(\d+):(\d{1,2}):(\d{1,2})$`)

// parseCue reads a cue sheet (UTF-8, or Latin-1 as older rippers wrote).
func parseCue(data []byte) (*cueSheet, error) {
	data = bytes.TrimPrefix(data, []byte("\xef\xbb\xbf"))
	text := string(data)
	if !utf8.ValidString(text) {
		r := make([]rune, len(data))
		for i, b := range data {
			r[i] = rune(b)
		}
		text = string(r)
	}
	cue := &cueSheet{}
	var file *cueFile
	var track *cueTrack
	sc := bufio.NewScanner(strings.NewReader(text))
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		cmd, rest, _ := strings.Cut(line, " ")
		rest = strings.TrimSpace(rest)
		switch strings.ToUpper(cmd) {
		case "REM":
			if k, v, _ := strings.Cut(rest, " "); strings.EqualFold(k, "DATE") && track == nil {
				cue.Date = unquote(v)
			}
		case "PERFORMER":
			if track != nil {
				track.Performer = unquote(rest)
			} else {
				cue.Performer = unquote(rest)
			}
		case "TITLE":
			if track != nil {
				track.Title = unquote(rest)
			} else {
				cue.Title = unquote(rest)
			}
		case "FILE":
			name := rest
			if i := strings.LastIndexByte(name, ' '); i > 0 && !strings.HasSuffix(name, `"`) {
				name = name[:i] // FILE "x.flac" WAVE / FILE x.flac WAVE
			} else if i := strings.LastIndex(name, `" `); i > 0 {
				name = name[:i+1]
			}
			cue.Files = append(cue.Files, cueFile{Name: unquote(name)})
			file, track = &cue.Files[len(cue.Files)-1], nil
		case "TRACK":
			if file == nil {
				return nil, errors.New("cue: TRACK before FILE")
			}
			numStr, _, _ := strings.Cut(rest, " ")
			n, err := strconv.Atoi(numStr)
			if err != nil {
				return nil, fmt.Errorf("cue: bad TRACK %q", rest)
			}
			file.Tracks = append(file.Tracks, cueTrack{N: n, Start: -1})
			track = &file.Tracks[len(file.Tracks)-1]
		case "INDEX":
			num, at, _ := strings.Cut(rest, " ")
			if track == nil || num != "01" {
				continue
			}
			m := reCueIndex.FindStringSubmatch(strings.TrimSpace(at))
			if m == nil {
				return nil, fmt.Errorf("cue: bad INDEX %q", rest)
			}
			mm, _ := strconv.Atoi(m[1])
			ss, _ := strconv.Atoi(m[2])
			ff, _ := strconv.Atoi(m[3])
			track.Start = (int64(mm)*60+int64(ss))*75 + int64(ff)
		}
	}
	for _, f := range cue.Files {
		for i, t := range f.Tracks {
			if t.Start < 0 || (i > 0 && t.Start <= f.Tracks[i-1].Start) {
				return nil, fmt.Errorf("cue: track %d has no usable INDEX 01", t.N)
			}
		}
	}
	return cue, nil
}

func unquote(s string) string {
	s = strings.TrimSpace(s)
	if len(s) >= 2 && s[0] == '"' && s[len(s)-1] == '"' {
		s = s[1 : len(s)-1]
	}
	return strings.TrimSpace(s)
}

// flacInfo is what splitting needs of a FLAC stream's header.
type flacInfo struct {
	streamInfo  []byte // the 34-byte STREAMINFO body
	rate        int64
	total       int64 // samples per channel
	minBlock    int64
	maxBlock    int64
	firstFrame  int64 // offset of the first audio frame
	seek        []seekPoint
	variable    bool // blocking strategy of the first frame
	headerFixed [2]byte
}

type seekPoint struct{ sample, offset int64 }

type readerAt interface {
	ReadAt(p []byte, off int64) (int, error)
}

func readFull(r readerAt, off int64, n int) ([]byte, error) {
	b := make([]byte, n)
	got, err := r.ReadAt(b, off)
	if got == n {
		return b, nil
	}
	if err == nil {
		err = io.ErrUnexpectedEOF
	}
	return b[:got], err
}

// readFLACInfo walks the metadata blocks (a cover picture is skipped, not read).
func readFLACInfo(r readerAt, size int64) (*flacInfo, error) {
	head, err := readFull(r, 0, 4)
	if err != nil || string(head) != "fLaC" {
		return nil, errors.New("flac: not a FLAC stream")
	}
	info := &flacInfo{}
	off := int64(4)
	for i := 0; i < 1024; i++ {
		h, err := readFull(r, off, 4)
		if err != nil {
			return nil, err
		}
		last, kind := h[0]&0x80 != 0, h[0]&0x7f
		n := int64(h[1])<<16 | int64(h[2])<<8 | int64(h[3])
		if off+4+n > size {
			return nil, errors.New("flac: metadata runs past the end")
		}
		switch kind {
		case 0:
			body, err := readFull(r, off+4, 34)
			if err != nil {
				return nil, err
			}
			info.streamInfo = body
			info.minBlock = int64(binary.BigEndian.Uint16(body[0:]))
			info.maxBlock = int64(binary.BigEndian.Uint16(body[2:]))
			info.rate = int64(body[10])<<12 | int64(body[11])<<4 | int64(body[12])>>4
			info.total = int64(body[13]&0x0f)<<32 | int64(binary.BigEndian.Uint32(body[14:]))
		case 3:
			if n <= 64<<10 {
				body, err := readFull(r, off+4, int(n))
				if err != nil {
					return nil, err
				}
				for p := 0; p+18 <= len(body); p += 18 {
					s := int64(binary.BigEndian.Uint64(body[p:]))
					if s >= 0 { // 0xFFFF... marks a placeholder
						info.seek = append(info.seek, seekPoint{s, int64(binary.BigEndian.Uint64(body[p+8:]))})
					}
				}
			}
		}
		off += 4 + n
		if last {
			break
		}
	}
	if info.streamInfo == nil || info.rate == 0 || info.total == 0 {
		return nil, errors.New("flac: no STREAMINFO with a length")
	}
	info.firstFrame = off
	w, err := readFull(r, off, 32)
	if err != nil || len(w) < 2 || w[0] != 0xff || w[1]&0xfe != 0xf8 {
		return nil, errors.New("flac: no frame after the metadata")
	}
	info.variable = w[1]&1 == 1
	return info, nil
}

var crc8Table = func() (t [256]byte) {
	for i := range t {
		c := byte(i)
		for j := 0; j < 8; j++ {
			if c&0x80 != 0 {
				c = c<<1 ^ 0x07
			} else {
				c <<= 1
			}
		}
		t[i] = c
	}
	return
}()

// frameAt parses a frame header at b[0:], returning its first sample; ok is
// false unless it is a valid header of this stream (CRC-8 included).
func (info *flacInfo) frameAt(b []byte) (sample int64, ok bool) {
	if len(b) < 6 || b[0] != 0xff || b[1]&0xfe != 0xf8 || (b[1]&1 == 1) != info.variable {
		return 0, false
	}
	bs, sr := b[2]>>4, b[2]&0x0f
	ch, bps := b[3]>>4, (b[3]>>1)&7
	if bs == 0 || sr == 15 || ch > 10 || bps == 3 || bps == 7 || b[3]&1 != 0 {
		return 0, false
	}
	// UTF-8 style coded number
	p := 4
	first := b[p]
	var v int64
	var extra int
	switch {
	case first&0x80 == 0:
		v = int64(first)
	case first&0xe0 == 0xc0:
		v, extra = int64(first&0x1f), 1
	case first&0xf0 == 0xe0:
		v, extra = int64(first&0x0f), 2
	case first&0xf8 == 0xf0:
		v, extra = int64(first&0x07), 3
	case first&0xfc == 0xf8:
		v, extra = int64(first&0x03), 4
	case first&0xfe == 0xfc:
		v, extra = int64(first&0x01), 5
	case first == 0xfe:
		extra = 6
	default:
		return 0, false
	}
	p++
	if len(b) < p+extra+4 {
		return 0, false
	}
	for i := 0; i < extra; i++ {
		if b[p]&0xc0 != 0x80 {
			return 0, false
		}
		v = v<<6 | int64(b[p]&0x3f)
		p++
	}
	switch bs {
	case 6:
		p++
	case 7:
		p += 2
	}
	switch sr {
	case 12:
		p++
	case 13, 14:
		p += 2
	}
	if len(b) < p+1 {
		return 0, false
	}
	var crc byte
	for _, x := range b[:p] {
		crc = crc8Table[crc^x]
	}
	if crc != b[p] {
		return 0, false
	}
	if info.variable {
		return v, true
	}
	return v * info.maxBlock, true
}

type frameHit struct{ offset, sample int64 }

// frames lists the valid frame headers in [off, off+n).
func (info *flacInfo) frames(ctx context.Context, r readerAt, off, n, size int64) ([]frameHit, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	off = max(off, info.firstFrame)
	n = min(n, size-off)
	if n <= 0 {
		return nil, nil
	}
	b, err := readFull(r, off, int(n))
	if err != nil && len(b) == 0 {
		return nil, err
	}
	var out []frameHit
	for i := 0; i+16 <= len(b); i++ {
		if b[i] != 0xff {
			continue
		}
		if s, ok := info.frameAt(b[i:min(i+32, len(b))]); ok && s < info.total {
			if len(out) > 0 && s <= out[len(out)-1].sample {
				continue // a false sync inside frame data
			}
			out = append(out, frameHit{off + int64(i), s})
		}
	}
	return out, nil
}

// frameFor finds the frame holding sample target (its start <= target).
func (info *flacInfo) frameFor(ctx context.Context, r readerAt, size, target int64) (frameHit, error) {
	if target <= 0 {
		return frameHit{info.firstFrame, 0}, nil
	}
	const window = 256 << 10
	perSample := float64(size-info.firstFrame) / float64(info.total)
	pos := info.firstFrame + int64(float64(target)*perSample)
	for _, sp := range info.seek {
		if sp.sample <= target {
			pos = info.firstFrame + sp.offset
		}
	}
	for try := 0; try < 12; try++ {
		hits, err := info.frames(ctx, r, pos, window, size)
		if err != nil {
			return frameHit{}, err
		}
		if len(hits) == 0 {
			pos -= window / 2
			if pos <= info.firstFrame {
				return frameHit{}, errors.New("flac: no frames found")
			}
			continue
		}
		if hits[0].sample > target {
			pos -= max(int64(float64(hits[0].sample-target)*perSample*1.2), window/2)
			continue
		}
		for i := len(hits) - 1; i >= 0; i-- {
			if hits[i].sample <= target {
				if i < len(hits)-1 || target < hits[i].sample+info.maxBlock {
					return hits[i], nil
				}
				// all before target: jump ahead
				pos = hits[i].offset + max(int64(float64(target-hits[i].sample)*perSample*0.9), 1)
				break
			}
		}
	}
	return frameHit{}, fmt.Errorf("flac: sample %d not located", target)
}

// trackHeader is a FLAC header for samples of the image: STREAMINFO with
// the track's length (MD5 unknown: zero) and its tags.
func trackHeader(info *flacInfo, samples int64, tags [][2]string) []byte {
	si := append([]byte(nil), info.streamInfo...)
	si[13] = si[13]&0xf0 | byte(samples>>32)&0x0f
	binary.BigEndian.PutUint32(si[14:], uint32(samples))
	for i := 18; i < 34; i++ {
		si[i] = 0
	}
	var vc bytes.Buffer
	le := func(n int) { binary.Write(&vc, binary.LittleEndian, uint32(n)) }
	vendor := "clid-engine"
	le(len(vendor))
	vc.WriteString(vendor)
	var kept [][2]string
	for _, t := range tags {
		if t[1] != "" {
			kept = append(kept, t)
		}
	}
	le(len(kept))
	for _, t := range kept {
		s := t[0] + "=" + t[1]
		le(len(s))
		vc.WriteString(s)
	}
	out := []byte("fLaC")
	out = append(out, 0, 0, 0, 34)
	out = append(out, si...)
	n := vc.Len()
	out = append(out, 0x80|4, byte(n>>16), byte(n>>8), byte(n))
	return append(out, vc.Bytes()...)
}

var reUnsafeName = regexp.MustCompile(`[/\\:*?"<>|\x00-\x1f]+`)

// splitCueImages adds a file per track for each FLAC image a .cue sheet in
// the job describes. Returns the number of tracks added.
func (e *Engine) splitCueImages(ctx context.Context, res *job.Result, files *job.Files) int {
	var cues, images []int
	for i, en := range res.Entries {
		switch strings.ToLower(path.Ext(en.Name)) {
		case ".cue":
			if en.Size > 0 && en.Size < 1<<20 {
				cues = append(cues, i)
			}
		case ".flac":
			if en.Packed == nil && en.Encryption == nil && len(en.Prefix) == 0 {
				images = append(images, i)
			}
		}
	}
	if len(cues) == 0 || len(images) == 0 {
		return 0
	}
	added := 0
	used := map[int]bool{}
	for _, ci := range cues {
		data := make([]byte, res.Entries[ci].Size)
		if n, err := files.Entry(res.Entries[ci]).ReadAtCtx(ctx, nntp.Read, data, 0); int64(n) != res.Entries[ci].Size && err != nil {
			e.log.Debug("cue: unreadable", "file", res.Entries[ci].Name, "err", err)
			continue
		}
		cue, err := parseCue(data)
		if err != nil {
			e.log.Debug("cue: not used", "file", res.Entries[ci].Name, "err", err)
			continue
		}
		for _, cf := range cue.Files {
			ii := -1
			for _, i := range images {
				if strings.EqualFold(res.Entries[i].Name, path.Base(strings.ReplaceAll(cf.Name, `\`, "/"))) {
					ii = i
				}
			}
			if ii < 0 && len(images) == 1 && len(cue.Files) == 1 {
				ii = images[0] // obfuscated or renamed image: the only FLAC in the job
			}
			if ii < 0 || used[ii] || len(cf.Tracks) < 2 {
				continue
			}
			tracks, err := e.cutImage(ctx, res.Entries[ii], files, cue, cf)
			if err != nil {
				e.log.Warn("cue: image not split", "file", res.Entries[ii].Name, "err", err)
				continue
			}
			used[ii] = true
			names := map[string]bool{}
			for _, en := range res.Entries {
				names[strings.ToLower(en.Name)] = true
			}
			for _, tr := range tracks {
				if !names[strings.ToLower(tr.Name)] { // the release has its tracks as files too: keep those
					names[strings.ToLower(tr.Name)] = true
					res.Entries = append(res.Entries, tr)
					added++
				}
			}
		}
	}
	return added
}

func (e *Engine) cutImage(ctx context.Context, img job.Entry, files *job.Files, cue *cueSheet, cf cueFile) ([]job.Entry, error) {
	cuts, err := cutTracks(ctx, &ctxEntryReader{ctx: ctx, r: files.Entry(img)}, img.Size, cue, cf)
	if err != nil {
		return nil, err
	}
	out := make([]job.Entry, len(cuts))
	for i, c := range cuts {
		out[i] = job.Entry{Name: c.name, Size: int64(len(c.head)) + c.to - c.from, FromArchive: img.FromArchive,
			Prefix: c.head, Pieces: job.SlicePieces(img.Pieces, c.from, c.to-c.from)}
	}
	return out, nil
}

// trackCut is one track: its header, then image bytes [from, to).
type trackCut struct {
	name     string
	head     []byte
	from, to int64
}

func cutTracks(ctx context.Context, r readerAt, size int64, cue *cueSheet, cf cueFile) ([]trackCut, error) {
	info, err := readFLACInfo(r, size)
	if err != nil {
		return nil, err
	}
	starts := make([]frameHit, len(cf.Tracks)+1)
	for i, t := range cf.Tracks {
		target := t.Start * info.rate / 75
		if starts[i], err = info.frameFor(ctx, r, size, target); err != nil {
			return nil, fmt.Errorf("track %d: %w", t.N, err)
		}
		if i > 0 && starts[i].offset <= starts[i-1].offset {
			return nil, fmt.Errorf("track %d starts before track %d", t.N, cf.Tracks[i-1].N)
		}
	}
	starts[len(cf.Tracks)] = frameHit{size, info.total}
	var out []trackCut
	for i, t := range cf.Tracks {
		from, to := starts[i], starts[i+1]
		performer := t.Performer
		if performer == "" {
			performer = cue.Performer
		}
		title := t.Title
		if title == "" {
			title = fmt.Sprintf("Track %02d", t.N)
		}
		head := trackHeader(info, to.sample-from.sample, [][2]string{
			{"TITLE", title}, {"ARTIST", performer}, {"ALBUMARTIST", cue.Performer}, {"ALBUM", cue.Title},
			{"TRACKNUMBER", strconv.Itoa(t.N)}, {"TRACKTOTAL", strconv.Itoa(len(cf.Tracks))}, {"DATE", cue.Date}})
		name := strings.TrimSpace(reUnsafeName.ReplaceAllString(fmt.Sprintf("%02d - %s", t.N, title), " ")) + ".flac"
		out = append(out, trackCut{name, head, from.offset, to.offset})
	}
	return out, nil
}

// ctxEntryReader reads an entry with an import's context.
type ctxEntryReader struct {
	ctx context.Context
	r   *job.EntryReader
}

func (c *ctxEntryReader) ReadAt(p []byte, off int64) (int, error) {
	return c.r.ReadAtCtx(c.ctx, nntp.Read, p, off)
}
