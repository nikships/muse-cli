import sys
from fontTools.ttLib import TTFont
need = "·…↵↑↓›◆✦✓✕●▤♥★◎▱▀⌂↗⠼⠹⠸⠴⠧⠦⠙⠏⠋⠇⚠⚙◷▼▶▲▣■▏▌⎘≡↳→←‹⇧◈◇╭╮╰╯─│┌┐└┘├┤┬┴┼━┃█▄▐░▒▓╔╗╚╝═║"
for f in sys.argv[1:]:
    t = TTFont(f, lazy=True)
    cmap = t.getBestCmap()
    miss = [c for c in need if ord(c) not in cmap]
    print(f"{f}: missing {len(miss)}: {''.join(miss)}")
