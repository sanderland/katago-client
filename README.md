# katago-client

Python client for KataGo's JSON analysis engine.

`v1` is intended to host code extracted from KaTrain that is reusable outside the app:

- subprocess lifecycle
- JSON query / response handling
- query cancellation and pondering
- analysis request payload building
- rules normalization

Non-goals for this library:

- GUI recovery flows
- KaTrain-specific config/resource resolution
- translation/UI concerns
