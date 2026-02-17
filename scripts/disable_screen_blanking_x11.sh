#!/usr/bin/env bash
# Put these in your X11 session startup (LXDE autostart etc.)
xset s off
xset s noblank
xset -dpms
unclutter -idle 0.1 -root &
