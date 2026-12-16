package archive

import (
	"archive/zip"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"path"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/nwaples/rardecode/v2"
	"github.com/javi11/sevenzip"
)

// Kinds of archive OpenPacked reads.
const (
	PackedRAR = "rar"
	Packed7z  = "7z"
	PackedZip = "zip"
)

// OpenPacked opens a compressed member of an archive set for reading from
// its start: compressed data can only be decoded in order, so there is no
// ReadAt. vols are the set's volumes in archive order. Nothing is written
// anywhere: the volumes are read where they are, as the decoder asks.
func OpenPacked(kind string, vols []Volume, member, password string) (io.ReadCloser, error) {
	if len(vols) == 0 {
		return nil, fmt.Errorf("archive: no volumes")
	}
	switch kind {
	case PackedRAR:
		return openPackedRAR(vols, member, password)
	case Packed7z:
		cat := newConcat(vols)
		r, err := sevenzip.NewReaderWithPassword(cat, cat.size, password)
		if err != nil {
			return nil, fmt.Errorf("archive: 7z: %w", err)
		}
		for _, f := range r.File {
			if samePath(f.Name, member) {
				return f.Open()
			}
		}
	case PackedZip:
		cat := newConcat(vols)
		r, err := zip.NewReader(cat, cat.size)
		if err != nil {
			return nil, fmt.Errorf("archive: zip: %w", err)
		}
		for _, f := range r.File {
			if samePath(f.Name, member) {
				return f.Open()
			}
		}
	default:
		return nil, fmt.Errorf("archive: unknown packed kind %q", kind)
	}
	return nil, fmt.Errorf("%w: %s is not in the archive", ErrCorrupt, member)
}

func samePath(a, b string) bool {
	clean := func(s string) string { return strings.Trim(strings.ReplaceAll(s, `\`, "/"), "/") }
	return clean(a) == clean(b)
}

// packedRAR reads one member of a RAR set through rardecode.
type packedRAR struct {
	*rardecode.ReadCloser
}

func openPackedRAR(vols []Volume, member, password string) (io.ReadCloser, error) {
	opts := []rardecode.Option{rardecode.FileSystem(volumeFS(vols))} // checksums on: a bad decode is a read error, not bad audio
	if password != "" {
		opts = append(opts, rardecode.Password(password))
	}
	rc, err := rardecode.OpenReader(firstVolumeName, opts...)
	if err != nil {
		return nil, fmt.Errorf("archive: rar: %w", err)
	}
	for {
		h, err := rc.Next() // a solid set decodes the members before this one; others are skipped
		if err != nil {
			rc.Close()
			if errors.Is(err, io.EOF) {
				return nil, fmt.Errorf("%w: %s is not in the archive", ErrCorrupt, member)
			}
			return nil, fmt.Errorf("archive: rar: %w", err)
		}
		if !h.IsDir && samePath(h.Name, member) {
			return packedRAR{rc}, nil
		}
	}
}

// firstVolumeName: rardecode asks for the next volumes by names it makes
// from this one ("x.part0002.rar", or "x.r00" for old-style sets);
// volumeFS answers by position, so the posted names never matter.
const firstVolumeName = "packed.part0001.rar"

var (
	rePackedPart = regexp.MustCompile(`(?i)\.part(\d+)\.rar$`)
	rePackedOld  = regexp.MustCompile(`(?i)\.r(\d{2,3})$`)
)

type volumeFS []Volume

func (v volumeFS) Open(name string) (fs.File, error) {
	i := -1
	switch {
	case rePackedPart.MatchString(name):
		n, _ := strconv.Atoi(rePackedPart.FindStringSubmatch(name)[1])
		i = n - 1
	case rePackedOld.MatchString(name):
		n, _ := strconv.Atoi(rePackedOld.FindStringSubmatch(name)[1])
		i = n + 1
	case strings.HasSuffix(strings.ToLower(name), ".rar"):
		i = 0
	}
	if i < 0 || i >= len(v) {
		return nil, &fs.PathError{Op: "open", Path: name, Err: fs.ErrNotExist}
	}
	return &volumeFile{vol: v[i], name: path.Base(name)}, nil
}

// volumeFile is one volume as an fs.File; ReadAt lets rardecode skip
// what it does not need without reading it.
type volumeFile struct {
	vol  Volume
	name string
	off  int64
}

func (f *volumeFile) Read(p []byte) (int, error) {
	if f.off >= f.vol.Size {
		return 0, io.EOF
	}
	p = p[:min(int64(len(p)), f.vol.Size-f.off)]
	n, err := f.vol.R.ReadAt(p, f.off)
	f.off += int64(n)
	if err == io.EOF && n > 0 {
		err = nil
	}
	return n, err
}

func (f *volumeFile) ReadAt(p []byte, off int64) (int, error) {
	if off >= f.vol.Size {
		return 0, io.EOF
	}
	short := int64(len(p)) > f.vol.Size-off
	if short {
		p = p[:f.vol.Size-off]
	}
	n, err := f.vol.R.ReadAt(p, off)
	if err == nil && short {
		err = io.EOF
	}
	return n, err
}

func (f *volumeFile) Seek(off int64, whence int) (int64, error) {
	switch whence {
	case io.SeekCurrent:
		off += f.off
	case io.SeekEnd:
		off += f.vol.Size
	}
	if off < 0 {
		return 0, fs.ErrInvalid
	}
	f.off = off
	return off, nil
}

func (f *volumeFile) Stat() (fs.FileInfo, error) { return volumeInfo{f}, nil }
func (f *volumeFile) Close() error               { return nil }

type volumeInfo struct{ f *volumeFile }

func (i volumeInfo) Name() string       { return i.f.name }
func (i volumeInfo) Size() int64        { return i.f.vol.Size }
func (i volumeInfo) Mode() fs.FileMode  { return 0o444 }
func (i volumeInfo) ModTime() time.Time { return time.Time{} }
func (i volumeInfo) IsDir() bool        { return false }
func (i volumeInfo) Sys() any           { return nil }
