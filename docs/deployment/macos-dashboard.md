# macOS dashboard app

The optional macOS app opens the local Codex LB dashboard in a dedicated window. It uses the same dashboard login and permissions as the browser.

## Build and open

On macOS 13 or later, install the Xcode Command Line Tools and clone the codex-lb repository. From the clone, run:

```bash
./desktop-app/build.sh
```

The build produces a locally signed `build/Codex LB.app` for the Mac that runs the build. You can pass a different output directory as the first argument.

Start the service using the [getting started guide](../getting-started.md) and keep it listening on `127.0.0.1:2455`. Open the app from Finder or run:

```bash
open "build/Codex LB.app"
```

The app connects to the running service. If the service is unavailable, start it and select **Retry** or press **Command-R** afterward. External HTTPS links open in the system browser. Select a save location when downloading a file from the dashboard.

OpenSpec: [macOS dashboard wrapper](https://github.com/Soju06/codex-lb/tree/main/openspec/changes/add-macos-dashboard-wrapper).
