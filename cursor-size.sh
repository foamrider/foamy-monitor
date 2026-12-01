#!/bin/bash
# Give each desktop service a deadline so a compositor timeout still reports
# the persistent change that gsettings already accepted.
bounded() { timeout --kill-after=1s 3s "$@"; }
schema=org.gnome.desktop.interface
theme=$(bounded gsettings get "$schema" cursor-theme) || exit 1
bounded gsettings set "$schema" cursor-size "$1" || exit 1
bounded hyprctl setcursor "${theme//\'/}" "$1" || exit 3
