# Loveland Pass snow tracker

Daily snow, weather and avalanche information for the Loveland Pass corridor, Colorado (Loveland ski area, Loveland Pass, Arapahoe Basin).

Live page: https://bensontopher.github.io/Loveland-Snow/

- Snow, precipitation and temperature: USDA NRCS SNOTEL Loveland Basin (602), 11,400 ft
- Ridgetop wind: Arapahoe Basin summit station (CAABT), via the Colorado Avalanche Information Center (CAIC)
- Snow surface temperature: Arapahoe Basin Pali station (CAABP) longwave radiation, via CAIC
- Avalanche danger and reported avalanches: CAIC

`update.py` runs every morning from `.github/workflows/update.yml` and appends the latest days to `data.json`.
Not an avalanche forecast: read the CAIC forecast at https://avalanche.state.co.us/.
