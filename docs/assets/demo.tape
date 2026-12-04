# The README's animated demo. Regenerate with `make demo-gif`.
#
# It records `contextlift demo`: the whole loop on a 7-row warehouse, with
# canned model answers, so it runs with no key, no network and no cloud. The
# output says that on screen. Everything else in it (the SQL execution, the
# paired test, the interval, the verdict) is the real code.
#
# Needs: brew install vhs ttyd ffmpeg

Output docs/assets/demo.gif

Require contextlift

Set Shell bash
Set FontSize 13
Set Width 1180
Set Height 640
Set Padding 20
Set Theme "Catppuccin Mocha"
Set Framerate 24
Set TypingSpeed 50ms

# Set a bare prompt and clean /tmp path so the follow-up commands fit cleanly.
Hide
Type "export TMPDIR=/tmp PS1='$ ' && clear"
Enter
Show

Sleep 400ms
Type "contextlift demo"
Sleep 350ms
Enter
Sleep 6s
