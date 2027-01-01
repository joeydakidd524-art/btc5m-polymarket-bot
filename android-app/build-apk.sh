#!/bin/sh
# Build a sideloadable debug APK on this Android device (Termux aapt2/d8/zipalign/apksigner).
# Same hand-linked pipeline as mobile/player-props-board/build-device-apk.sh in OpenCodeGameStudios.
# Output: build-local/BTC5mBot-debug.apk (debug-signed; installs over previous builds of same package).
set -eu
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
BOT="$(dirname "$ROOT")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
ANDROID_JAR="${ANDROID_JAR:-$HOME/android-sdk/platforms/android-36/android.jar}"
OUT_DIR="$ROOT/build-local"
mkdir -p "$OUT_DIR" "$WORK/src/com/btc5mpaperbot/app" "$WORK/assets" \
         "$WORK/res/values" "$WORK/res/xml" "$WORK/classes" "$WORK/dex"
cp -r "$ROOT/res/." "$WORK/res/"
cp "$BOT/mobile/index.html" "$WORK/assets/index.html"
# Optional: bake a hosted server URL into the APK (no user setup).
# Example: SERVER_URL=https://your-bot.onrender.com bash android-app/build-apk.sh
if [ -n "${SERVER_URL:-}" ]; then
  python3 - <<PY2
p='$WORK/assets/index.html'
s=open(p).read()
s=s.replace('window.BTC5M_SERVER_URL ||', 'window.BTC5M_SERVER_URL || ' + repr("${SERVER_URL}") + ' ||', 1)
open(p,'w').write(s)
print('baked SERVER_URL')
PY2
fi
cp "$BOT/mobile/icon-192.png" "$WORK/assets/icon-192.png"
cp "$BOT/mobile/apple-touch-icon.png" "$WORK/assets/apple-touch-icon.png"
cp "$BOT/mobile/manifest.webmanifest" "$WORK/assets/manifest.webmanifest" 2>/dev/null || true
cp "$BOT/mobile/sw.js" "$WORK/assets/sw.js" 2>/dev/null || true
cp "$BOT/mobile/icon-512.png" "$WORK/assets/icon-512.png" 2>/dev/null || true
mkdir -p "$WORK/assets/assets"
cp -r "$BOT/mobile/assets/." "$WORK/assets/assets/" 2>/dev/null || true
cp "$ROOT/offline.html" "$WORK/assets/offline.html"

printf '%s\n' '<?xml version="1.0" encoding="utf-8"?>' \
  '<resources><string name="app_name">WAAN</string></resources>' > "$WORK/res/values/strings.xml"

cat > "$WORK/res/values/themes.xml" <<'EOF'
<?xml version="1.0" encoding="utf-8"?>
<resources>
    <style name="AppTheme" parent="@android:style/Theme.Material.NoActionBar">
        <item name="android:windowBackground">#0B0E14</item>
        <item name="android:statusBarColor">#0B0E14</item>
        <item name="android:navigationBarColor">#0B0E14</item>
        <item name="android:windowLightStatusBar">false</item>
        <item name="android:windowLightNavigationBar">false</item>
    </style>
</resources>
EOF

cat > "$WORK/res/xml/network_security_config.xml" <<'EOF'
<?xml version="1.0" encoding="utf-8"?>
<network-security-config>
    <domain-config cleartextTrafficPermitted="true">
        <domain includeSubdomains="false">127.0.0.1</domain>
        <domain includeSubdomains="false">localhost</domain>
    </domain-config>
    <base-config cleartextTrafficPermitted="false">
        <trust-anchors>
            <certificates src="system" />
        </trust-anchors>
    </base-config>
</network-security-config>
EOF

cat > "$WORK/AndroidManifest.xml" <<'EOF'
<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.btc5mpaperbot.app">
    <uses-permission android:name="android.permission.INTERNET" />
    <uses-permission android:name="android.permission.ACCESS_NETWORK_STATE" />
    <uses-permission android:name="android.permission.POST_NOTIFICATIONS" />
    <application android:label="@string/app_name" android:icon="@mipmap/ic_launcher"
        android:theme="@style/AppTheme" android:allowBackup="false"
        android:usesCleartextTraffic="true" android:networkSecurityConfig="@xml/network_security_config">
        <activity android:name=".MainActivity" android:exported="true"
            android:configChanges="orientation|screenSize|keyboardHidden|uiMode">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
EOF

cat > "$WORK/src/com/btc5mpaperbot/app/MainActivity.java" <<'EOF'
package com.btc5mpaperbot.app;
import android.app.Activity;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;
import android.webkit.JavascriptInterface;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/** WAAN shell.
 *  Auto-updates: loads remote server URL when baked/configured, falls back to
 *  bundled dashboard (assets/index.html) when offline. */
public class MainActivity extends Activity {
    private WebView web;
    private boolean wasPaused = false;
    private long pausedAtMs = 0;
    private static final String SIGNAL_CHANNEL = "btc5m_signals";
    private static final int NOTIF_PERM_REQUEST = 1001;
    private static final String BAKED_SERVER_URL = "__BTC5M_SERVER_URL__";

    private void postSignalNotification(String title, String body) {
        try {
            if (Build.VERSION.SDK_INT >= 33
                    && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                       != PackageManager.PERMISSION_GRANTED) return;
            NotificationManager nm = (NotificationManager)
                getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;
            if (Build.VERSION.SDK_INT >= 26) {
                nm.createNotificationChannel(new NotificationChannel(
                    SIGNAL_CHANNEL, "Trade signals", NotificationManager.IMPORTANCE_HIGH));
            }
            PendingIntent pi = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
            Notification n = new Notification.Builder(this, SIGNAL_CHANNEL)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle(title == null ? "BTC 5m signal" : title)
                .setContentText(body == null ? "" : body)
                .setStyle(new Notification.BigTextStyle().bigText(body))
                .setContentIntent(pi)
                .setAutoCancel(true)
                .build();
            nm.notify((String.valueOf(title) + String.valueOf(body)).hashCode(), n);
        } catch (Exception ignored) {}
    }

    @Override protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(true);
        s.setAllowContentAccess(true);
        // Bundled file:// shell must be able to fetch http://127.0.0.1:8765/api/*
        s.setAllowUniversalAccessFromFileURLs(true);
        s.setAllowFileAccessFromFileURLs(true);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        s.setSafeBrowsingEnabled(true);
        s.setBuiltInZoomControls(false);
        s.setDisplayZoomControls(false);
        s.setTextZoom(100);
        web.setScrollbarFadingEnabled(false);
        web.setBackgroundColor(0xFF0B0E14);
        web.setFocusable(true);
        web.setFocusableInTouchMode(true);
        getWindow().setStatusBarColor(0xFF0B0E14);
        getWindow().setNavigationBarColor(0xFF0B0E14);
        final String localFileUrl = "file:///android_asset/index.html";
        final String localServerUrl = "http://127.0.0.1:8765";
        final String bakedRemote = (BAKED_SERVER_URL != null && BAKED_SERVER_URL.startsWith("http")) ? BAKED_SERVER_URL : "";
        web.setWebViewClient(new WebViewClient() {
            private boolean triedRemote = false;
            private void fallback(WebView v, String failingUrl) {
                try {
                    if (failingUrl == null) return;
                    if (failingUrl.startsWith(localServerUrl) && bakedRemote.length() > 0 && !triedRemote) {
                        triedRemote = true;
                        v.stopLoading(); v.loadUrl(bakedRemote); return;
                    }
                    if (!failingUrl.startsWith("file:")) {
                        v.stopLoading(); v.loadUrl(localFileUrl);
                    }
                } catch (Exception ignored) {}
            }
            @Override public boolean onRenderProcessGone(WebView v,
                    android.webkit.RenderProcessGoneDetail detail) {
                try { recreate(); } catch (Exception ignored) {}
                return true;
            }
            @Override public void onReceivedError(WebView v, int code, String desc, String failingUrl) {
                fallback(v, failingUrl);
            }
            @Override public void onReceivedError(WebView v, android.webkit.WebResourceRequest req,
                    android.webkit.WebResourceError err) {
                try {
                    if (req != null && req.isForMainFrame() && req.getUrl() != null) {
                        fallback(v, req.getUrl().toString());
                    }
                } catch (Exception ignored) {}
            }
        });
        web.addJavascriptInterface(new Object() {
            @JavascriptInterface public void notify(String title, String body) {
                postSignalNotification(title, body);
            }
        }, "AndroidBot");
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                   != PackageManager.PERMISSION_GRANTED) {
            try { requestPermissions(
                new String[]{android.Manifest.permission.POST_NOTIFICATIONS},
                NOTIF_PERM_REQUEST); } catch (Exception ignored) {}
        }
        String startUrl = (bakedRemote.length() > 0) ? localServerUrl : localFileUrl;
        web.getSettings().setCacheMode(WebSettings.LOAD_DEFAULT);
        web.loadUrl(startUrl);
        setContentView(web);
    }

    @Override public void onBackPressed() {
        if (web != null && web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }

    @Override protected void onPause() {
        wasPaused = true;
        pausedAtMs = System.currentTimeMillis();
        super.onPause();
        try { if (web != null) { web.onPause(); web.pauseTimers(); } } catch (Exception ignored) {}
    }

    @Override protected void onResume() {
        super.onResume();
        try {
            if (web != null) {
                web.onResume();
                web.resumeTimers();
                if (wasPaused) {
                    final long awayMs = System.currentTimeMillis() - pausedAtMs;
                    // pauseTimers() freezes all JS timers while backgrounded;
                    // wake the dashboard explicitly so it reloads the current
                    // 5m window instead of showing the chart the user left on.
                    web.evaluateJavascript(
                        "(function(){try{if(typeof window.btc5mResume==='function'){window.btc5mResume();return 'refreshed';}return 'no-hook';}catch(e){return 'blank';}})()",
                        value -> {
                            try {
                                boolean blank = value == null || value.indexOf("blank") >= 0;
                                boolean noHook = value != null && value.indexOf("no-hook") >= 0;
                                if (blank || noHook || awayMs > 60000) web.reload();
                            } catch (Exception ignored) {}
                        });
                }
            }
        } catch (Exception ignored) {}
        wasPaused = false;
    }

    @Override protected void onDestroy() {
        try { if (web != null) web.destroy(); } catch (Exception ignored) {}
        super.onDestroy();
    }
}
EOF

# Bake server URL into APK for auto-updates (loads remote UI when available).
if [ -n "${SERVER_URL:-}" ]; then
  python3 - "$WORK" "$SERVER_URL" <<'PY2'
import sys, pathlib
work, url = sys.argv[1], sys.argv[2]
p = pathlib.Path(work + "/src/com/btc5mpaperbot/app/MainActivity.java")
s = p.read_text()
p.write_text(s.replace('__BTC5M_SERVER_URL__', url))
print('baked SERVER_URL into MainActivity')
PY2
else
  python3 - "$WORK" <<'PY2'
import sys, pathlib
work = sys.argv[1]
p = pathlib.Path(work + "/src/com/btc5mpaperbot/app/MainActivity.java")
s = p.read_text()
p.write_text(s.replace('__BTC5M_SERVER_URL__', ''))
print('no SERVER_URL baked (local mode)')
PY2
fi

javac -cp "$ANDROID_JAR" -d "$WORK/classes" "$WORK/src/com/btc5mpaperbot/app/MainActivity.java"
d8 --lib "$ANDROID_JAR" --output "$WORK/dex" $(find "$WORK/classes" -name '*.class')
aapt2 compile --dir "$WORK/res" -o "$WORK/res.zip"
aapt2 link -o "$WORK/app-unsigned.apk" --version-code 4 --version-name 1.3 -I "$ANDROID_JAR" \
  --manifest "$WORK/AndroidManifest.xml" -A "$WORK/assets" \
  --min-sdk-version 26 --target-sdk-version 35 --auto-add-overlay "$WORK/res.zip"
(cd "$WORK/dex" && zip -q "$WORK/app-unsigned.apk" classes.dex)
KS="$OUT_DIR/debug.keystore"
if [ ! -f "$KS" ]; then
  keytool -genkeypair -keystore "$KS" -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 \
    -storepass android -keypass android -dname "CN=Android Debug,O=WAAN,C=US" >/dev/null 2>&1
fi
zipalign -f -p 4 "$WORK/app-unsigned.apk" "$WORK/app-aligned.apk"
apksigner sign --ks "$KS" --ks-pass pass:android --key-pass pass:android \
  --out "$OUT_DIR/BTC5mBot-debug.apk" "$WORK/app-aligned.apk"
apksigner verify --print-certs "$OUT_DIR/BTC5mBot-debug.apk" | head -3
echo "Built: $OUT_DIR/BTC5mBot-debug.apk"

# Auto-install: if adb is available and a device is attached, install the APK.
ADB="${ADB:-}"
if [ -z "$ADB" ]; then
  for d in /data/user/0/ai.antigem/files/usr/bin/adb /usr/bin/adb /data/user/adb; do
    if [ -x "$d" ]; then ADB="$d"; break; fi
  done
fi
if [ -n "$ADB" ] && [ -x "$ADB" ] && "$ADB" devices 2>/dev/null | awk 'NR>1 && $2=="device"{found=1} END{exit !found}'; then
  echo "Installing via adb..."
  "$ADB" install -r "$OUT_DIR/BTC5mBot-debug.apk" && echo "Auto-install done." || echo "Auto-install failed (non-fatal)."
else
  echo "No adb/device attached; skipping auto-install."
fi
