"""The _smoke case's hidden check: calc.add exists and adds."""

import calc

if calc.add(2, 3) != 5:
    raise SystemExit("calc.add(2, 3) is not 5")
