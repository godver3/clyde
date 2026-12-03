package job

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"github.com/godver3/cli_debrid/engine/internal/stream"
)

// Compressed archive members: music jobs (Options.Packed) stream them by
// decoding in order; other jobs fail on them as before.
func TestPackedMembersStreamOnlyWhenAsked(t *testing.T) {
	cases := []struct {
		tool string
		args []string
		glob string
	}{
		{"zip", []string{"-q", "-6", "album.zip", "01 - Song.flac", "02 - Other.flac"}, "album.zip"},
		{"7z", []string{"a", "-mx=5", "-ms=on", "-v40k", "album.7z", "01 - Song.flac", "02 - Other.flac"}, "album.7z.*"},
	}
	for _, c := range cases {
		t.Run(c.tool, func(t *testing.T) {
			bin, err := exec.LookPath(c.tool)
			if err != nil {
				t.Skip(c.tool + " not installed")
			}
			dir := t.TempDir()
			songs := map[string][]byte{"01 - Song.flac": compressible(1, 300_000), "02 - Other.flac": compressible(2, 200_000)}
			for name, b := range songs {
				os.WriteFile(filepath.Join(dir, name), b, 0o644)
			}
			cmd := exec.Command(bin, c.args...)
			cmd.Dir = dir
			if b, err := cmd.CombinedOutput(); err != nil {
				t.Fatalf("%v\n%s", err, b)
			}
			parts, _ := filepath.Glob(filepath.Join(dir, c.glob))
			e := newEnv(t)
			for _, p := range parts {
				b, _ := os.ReadFile(p)
				e.post(filepath.Base(p), filepath.Base(p), b)
			}

			// Not music: nothing streamable, as before.
			if res, err := e.build(); err == nil || len(res.Entries) != 0 {
				t.Fatalf("without Packed: entries %v, err %v", entryNames(res), err)
			}

			res, err := Build(context.Background(), e.c, e.cache, e.nzb, Options{Parallel: 4, Packed: true})
			if err != nil {
				t.Fatal(err)
			}
			if len(res.Entries) != 2 {
				t.Fatalf("entries %v failures %v", entryNames(res), res.Failures)
			}
			fs, err := Open(res, e.nzb, e.c, stream.NewCache(64<<20), stream.ReadAhead{Segments: 2})
			if err != nil {
				t.Fatal(err)
			}
			defer fs.Close()
			for _, en := range res.Entries {
				want := songs[en.Name]
				if en.Packed == nil || en.Size != int64(len(want)) || len(en.Pieces) == 0 {
					t.Fatalf("%s: packed %v size %d pieces %d", en.Name, en.Packed, en.Size, len(en.Pieces))
				}
				r := fs.Entry(en)
				// The tail first (a scanner's ID3v1 look), then the start, then all of it.
				tail := make([]byte, 128)
				if n, err := r.ReadAt(tail, en.Size-128); n != 128 || (err != nil && err != io.EOF) || !bytes.Equal(tail, want[len(want)-128:]) {
					t.Fatalf("%s tail: %d %v", en.Name, n, err)
				}
				head := make([]byte, 4096)
				if _, err := r.ReadAt(head, 0); err != nil || !bytes.Equal(head, want[:4096]) {
					t.Fatalf("%s head: %v", en.Name, err)
				}
				all := make([]byte, en.Size)
				if n, err := fs.Entry(en).ReadAt(all, 0); int64(n) != en.Size || (err != nil && err != io.EOF) || !bytes.Equal(all, want) {
					t.Fatalf("%s: read %d: %v", en.Name, n, err)
				}
				if _, err := r.ReadAt(make([]byte, 1), en.Size); !errors.Is(err, io.EOF) {
					t.Fatalf("%s: read past the end: %v", en.Name, err)
				}
			}
		})
	}
}

// Decoded bytes are capped: members not being read are dropped and decoded
// again when read later.
func TestPackedMemoryLimit(t *testing.T) {
	bin, err := exec.LookPath("zip")
	if err != nil {
		t.Skip("zip not installed")
	}
	old := PackedMemoryLimit
	PackedMemoryLimit = 250_000
	defer func() { PackedMemoryLimit = old }()
	dir := t.TempDir()
	a, b := compressible(3, 200_000), compressible(4, 200_000)
	os.WriteFile(filepath.Join(dir, "a.mp3"), a, 0o644)
	os.WriteFile(filepath.Join(dir, "b.mp3"), b, 0o644)
	cmd := exec.Command(bin, "-q", "x.zip", "a.mp3", "b.mp3")
	cmd.Dir = dir
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("%v\n%s", err, out)
	}
	e := newEnv(t)
	data, _ := os.ReadFile(filepath.Join(dir, "x.zip"))
	e.post("x.zip", "x.zip", data)
	res, err := Build(context.Background(), e.c, e.cache, e.nzb, Options{Parallel: 4, Packed: true})
	if err != nil {
		t.Fatal(err)
	}
	fs, _ := Open(res, e.nzb, e.c, stream.NewCache(64<<20), stream.ReadAhead{Segments: 2})
	defer fs.Close()
	byName := map[string]Entry{}
	for _, en := range res.Entries {
		byName[en.Name] = en
	}
	for _, step := range []struct {
		name string
		want []byte
	}{{"a.mp3", a}, {"b.mp3", b}, {"a.mp3", a}} {
		got := make([]byte, len(step.want))
		if _, err := fs.Entry(byName[step.name]).ReadAt(got, 0); err != nil || !bytes.Equal(got, step.want) {
			t.Fatalf("%s: %v", step.name, err)
		}
		packedMu.Lock()
		over := packedBytes > PackedMemoryLimit
		packedMu.Unlock()
		if over {
			t.Fatalf("after %s: %d decoded bytes kept, limit %d", step.name, packedBytes, PackedMemoryLimit)
		}
	}
}

// compressible is pseudo-random text-like data that compression shrinks.
func compressible(seed int64, n int) []byte {
	words := [][]byte{[]byte("la "), []byte("da "), []byte("dee "), []byte("blue "), []byte("ba ")}
	r := random(seed, n)
	out := make([]byte, 0, n)
	for i := 0; len(out) < n; i++ {
		out = append(out, words[int(r[i%len(r)])%len(words)]...)
	}
	return out[:n]
}
