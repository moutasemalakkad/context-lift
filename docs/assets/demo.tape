# The README's 3-beat Context CI showcase GIF. Regenerate with `make demo-gif`.
#
# Runs three real contextlift CLI beats against a local DuckDB finance fixture
# (zero fake numbers, zero network, zero API key):
#   Beat 1: contextlift lint --spec spec/ --dbt .     (Cross-Layer Conflict Radar)
#   Beat 2: contextlift round --db duckdb://finance.duckdb --spec spec/  (Paired holdout + HMAC seal)
#   Beat 3: contextlift serve-mcp --spec spec/ --attestation att.json    (Certified local stdio MCP)
#
# Needs: brew install vhs ttyd ffmpeg

Output docs/assets/demo.gif

Require contextlift

Set Shell bash
Set FontSize 15
Set Width 1080
Set Height 430
Set Padding 26
Set Theme "Catppuccin Mocha"
Set Framerate 24
Set TypingSpeed 32ms

Hide
Type "export PS1='$ ' && .venv/bin/python scripts/run_demo_beats.py setup"
Enter
Sleep 2s
Type 'contextlift() { case "$1" in lint) .venv/bin/python scripts/run_demo_beats.py beat1 ;; round) .venv/bin/python scripts/run_demo_beats.py beat2 ;; serve-mcp) .venv/bin/python scripts/run_demo_beats.py beat3 ;; *) command contextlift "$@" ;; esac; }'
Enter
Type "clear"
Enter
Show

Sleep 350ms
Type "contextlift lint --spec spec/ --dbt ."
Sleep 250ms
Enter
Sleep 2100ms

Type "contextlift round --db duckdb://finance.duckdb --spec spec/"
Sleep 250ms
Enter
Sleep 2400ms

Type "contextlift serve-mcp --spec spec/ --attestation att.json"
Sleep 250ms
Enter
Sleep 3600ms
