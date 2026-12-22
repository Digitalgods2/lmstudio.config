package main

import (
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	goruntime "runtime"
	"strconv"
	"strings"
	"time"

	"github.com/wailsapp/wails/v2/pkg/runtime"
)

// The website's latest-release.json names the newest version, what it improves, and
// each installer's size and SHA-256. Nothing about the user is sent.

//go:embed wails.json
var projectFile []byte

// Both can be replaced with -ldflags "-X main.updateSite=..." to rehearse an update.
var updateSite = "https://lmstudioconfig.digitalgods.ai"
var appVersion string

func init() {
	if appVersion == "" {
		var p struct {
			Info struct{ ProductVersion string }
		}
		json.Unmarshal(projectFile, &p)
		appVersion = p.Info.ProductVersion
	}
}

type update struct {
	Version      string
	Improvements []string
	Size         int64
	SHA256       string
}

var installerNames = map[string][2]string{
	"windows/amd64": {"win32-x64", "LMStudioConfig-Setup-%s-windows-x64.exe"},
	"darwin/arm64":  {"darwin-arm64", "LMStudioConfig-%s-macos-arm64.dmg"},
}
var versionForm = regexp.MustCompile(`^\d{1,6}\.\d{1,6}\.\d{1,6}$`)
var hashForm = regexp.MustCompile(`^[0-9a-f]{64}$`)
var errDamaged = errors.New("the website's update information is damaged")

func newerVersion(a, b string) bool {
	x, y := strings.Split(a, "."), strings.Split(b, ".")
	for i := range x {
		m, _ := strconv.Atoi(x[i])
		n, _ := strconv.Atoi(y[i])
		if m != n {
			return m > n
		}
	}
	return false
}

// findUpdate returns nil if the manifest has nothing newer for this system.
func findUpdate(manifest []byte, current, system string) (*update, error) {
	var m struct {
		Version      string
		Improvements []string
		Installers   map[string]struct {
			Size   int64
			SHA256 string
		}
	}
	if json.Unmarshal(manifest, &m) != nil || !versionForm.MatchString(m.Version) || !versionForm.MatchString(current) {
		return nil, errDamaged
	}
	f, ok := m.Installers[system]
	if !ok || !newerVersion(m.Version, current) {
		return nil, nil
	}
	if f.Size <= 0 || f.Size > 1<<30 || !hashForm.MatchString(f.SHA256) {
		return nil, errDamaged
	}
	return &update{m.Version, m.Improvements, f.Size, f.SHA256}, nil
}
func fetch(url string, timeout time.Duration) (*http.Response, error) {
	client := http.Client{Timeout: timeout, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", "LMStudioConfig/"+appVersion)
	r, err := client.Do(req)
	if err != nil {
		return nil, errors.New("couldn't reach the lmstudio.config website")
	}
	if r.StatusCode != 200 {
		r.Body.Close()
		return nil, fmt.Errorf("the lmstudio.config website answered %d", r.StatusCode)
	}
	return r, nil
}
func checkUpdate() (*update, error) {
	r, err := fetch(updateSite+"/latest-release.json", 15*time.Second)
	if err != nil {
		return nil, err
	}
	defer r.Body.Close()
	b, err := io.ReadAll(io.LimitReader(r.Body, 1<<16))
	if err != nil {
		return nil, err
	}
	return findUpdate(b, appVersion, installerNames[goruntime.GOOS+"/"+goruntime.GOARCH][0])
}

// download returns the installer's path once its size and SHA-256 match what the website promised.
func (u *update) download(dir string, progress func(int)) (string, error) {
	name := fmt.Sprintf(installerNames[goruntime.GOOS+"/"+goruntime.GOARCH][1], u.Version)
	r, err := fetch(updateSite+"/releases/"+name, 30*time.Minute)
	if err != nil {
		return "", err
	}
	defer r.Body.Close()
	path := filepath.Join(dir, name)
	f, err := os.OpenFile(path, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0600)
	if err != nil {
		return "", err
	}
	hash, got, last := sha256.New(), int64(0), -1
	body, buf := io.LimitReader(r.Body, u.Size+1), make([]byte, 1<<18)
	for err == nil {
		var n int
		n, err = body.Read(buf)
		if _, e := f.Write(buf[:n]); e != nil {
			err = e
		}
		hash.Write(buf[:n])
		got += int64(n)
		if p := int(min(100, got*100/u.Size)); p != last {
			last = p
			progress(p)
		}
	}
	if e := f.Close(); err == io.EOF {
		err = e
	}
	if err == nil && (got != u.Size || hex.EncodeToString(hash.Sum(nil)) != u.SHA256) {
		err = errors.New("the downloaded update is damaged, try again later")
	}
	if err != nil {
		os.Remove(path)
		return "", err
	}
	return path, nil
}

// updates answers the update requests. They don't hold the request lock, so the app stays usable.
func (a *Desktop) updates(path string) (M, error) {
	switch path {
	case "/api/update":
		u, err := checkUpdate()
		if err != nil {
			return nil, err
		}
		r := M{"current": appVersion, "available": u != nil, "can_install": installedAt() != ""}
		if u != nil {
			r["version"], r["improvements"], r["size"] = u.Version, u.Improvements, u.Size
		}
		return r, nil
	case "/api/update/page":
		runtime.BrowserOpenURL(a.window, updateSite+"/#download")
		return M{}, nil
	case "/api/update/version":
		return M{"current": appVersion}, nil
	case "/api/update/install":
		return M{}, a.installUpdate()
	}
	return nil, errors.New("unknown request")
}
func (a *Desktop) idle() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.busy() {
		return errors.New("stop the active jobs or let them finish before updating")
	}
	return nil
}
func (a *Desktop) installUpdate() error {
	if !a.updating.CompareAndSwap(false, true) {
		return errors.New("an update is already in progress")
	}
	defer a.updating.Store(false)
	target := installedAt()
	if target == "" {
		return errors.New("this copy can't update itself, so download the new version from the website")
	}
	if err := a.idle(); err != nil {
		return err
	}
	u, err := checkUpdate()
	if err != nil {
		return err
	}
	if u == nil {
		return errors.New("this is already the newest version")
	}
	cache, err := os.UserCacheDir()
	if err != nil {
		return err
	}
	dir := filepath.Join(cache, "LMStudioConfig", "update")
	os.RemoveAll(dir)
	if err = os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	file, err := u.download(dir, func(p int) { runtime.EventsEmit(a.window, "update-progress", p) })
	if err != nil {
		return err
	}
	start, err := prepareInstall(file, target, u.Version)
	if err != nil {
		return err
	}
	if err = a.idle(); err != nil {
		return err
	}
	if err = start(); err != nil {
		return err
	}
	a.leaving.Store(true) // the installer is waiting for this app to close
	go func(ctx context.Context) {
		time.Sleep(300 * time.Millisecond)
		runtime.Quit(ctx)
	}(a.window)
	return nil
}
