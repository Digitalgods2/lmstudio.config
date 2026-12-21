//go:build !uicheck

package main

import "context"

var uiCheck func(context.Context)

func cleanupUI() {}
