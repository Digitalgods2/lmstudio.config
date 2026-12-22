package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

// installedAt is the .app that can be replaced, or "" for a copy that can't update itself.
func installedAt() string {
	exe, err := os.Executable()
	if err != nil {
		return ""
	}
	app := filepath.Dir(filepath.Dir(filepath.Dir(exe)))
	if filepath.Ext(app) != ".app" || strings.Contains(app, "/AppTranslocation/") || unix.Access(filepath.Dir(app), unix.W_OK) != nil {
		return ""
	}
	return app
}

var teamForm = regexp.MustCompile(`(?m)^TeamIdentifier=([A-Z0-9]{10})$`)

func team(app string) string {
	out, _ := exec.Command("/usr/bin/codesign", "-dv", "--verbose=2", app).CombinedOutput()
	if m := teamForm.FindSubmatch(out); m != nil {
		return string(m[1])
	}
	return ""
}

// prepareInstall copies the new app beside the old one, after checking who made it.
func prepareInstall(dmg, target, version string) (func() error, error) {
	damaged := errors.New("the downloaded update is damaged, try again later")
	mount, err := os.MkdirTemp("", "lmconfig-update-")
	if err != nil {
		return nil, err
	}
	defer os.Remove(mount)
	if exec.Command("/usr/bin/hdiutil", "attach", "-quiet", "-nobrowse", "-readonly", "-mountpoint", mount, dmg).Run() != nil {
		return nil, damaged
	}
	defer exec.Command("/usr/bin/hdiutil", "detach", "-quiet", "-force", mount).Run()
	app := filepath.Join(mount, "LMStudioConfig.app")
	if exec.Command("/usr/bin/codesign", "--verify", "--deep", "--strict", app).Run() != nil {
		return nil, damaged
	}
	found, _ := exec.Command("/usr/bin/plutil", "-extract", "CFBundleShortVersionString", "raw", "-o", "-", filepath.Join(app, "Contents/Info.plist")).Output()
	if maker := team(app); strings.TrimSpace(string(found)) != version || maker == "" || maker != team(target) {
		return nil, errors.New("the downloaded update isn't from the maker of this app")
	}
	staged := filepath.Join(filepath.Dir(target), ".LMStudioConfig update.app")
	os.RemoveAll(staged)
	if exec.Command("/usr/bin/ditto", app, staged).Run() != nil {
		return nil, errors.New("couldn't copy the update next to the app")
	}
	return func() error {
		c := exec.Command("/bin/sh", "-c", swapApp, "lmconfig-update", strconv.Itoa(os.Getpid()), target, staged)
		c.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
		return c.Start()
	}, nil
}

// Waits for this app to quit, swaps in the new one (putting the old one back if that fails), and opens it.
const swapApp = `while kill -0 "$1" 2>/dev/null; do sleep 0.3; done
rm -rf "$3.old"
if mv "$2" "$3.old"; then
  if mv "$3" "$2"; then rm -rf "$3.old"; else mv "$3.old" "$2"; fi
fi
open "$2"`
