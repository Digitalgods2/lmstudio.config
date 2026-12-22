//go:build !windows && !darwin

package main

import "errors"

func installedAt() string { return "" }
func prepareInstall(_, _, _ string) (func() error, error) {
	return nil, errors.New("updates aren't available on this system")
}
