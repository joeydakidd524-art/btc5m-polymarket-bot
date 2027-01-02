# WAAN Standalone Android (scaffold)

Goal: embed the existing Python bot (`btc5m_bot.py`, `app_server.py`) unchanged inside an Android APK (no Termux/Python dependency).

## Status
- Python sources copied unchanged into `app/src/main/python/`.
- This environment has Java/Gradle/Android SDK jars but **no Android NDK** and no verified Chaquopy artifacts cached, so a full embedded-Python APK build is not completed here.

## To build fully (normal Android build machine)
1. Install Android Studio / SDK + NDK.
2. Use Chaquopy Gradle plugin.
3. Add Python sources in `app/src/main/python/` (already copied, unchanged).
4. Start local server/bot from Android foreground service, then load WebView at `http://127.0.0.1:8765`.
5. `./gradlew assembleDebug`

## Safety
Do not rewrite trading logic; keep `btc5m_bot.py` behavior identical.
