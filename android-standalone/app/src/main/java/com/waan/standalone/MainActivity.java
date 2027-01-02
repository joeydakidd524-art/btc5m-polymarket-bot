package com.waan.standalone;

import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.content.FileProvider;
import java.io.File;

public class MainActivity extends AppCompatActivity {
    private WebView web;
    private final Handler h = new Handler(Looper.getMainLooper());
    // cv= cache-busts the pre-no-cache WebView entry once; the server now sends no-store.
    private final String url = "http://127.0.0.1:8765/?cv=1.0.5";

    private final Runnable load = new Runnable() {
        @Override public void run() {
            if (web != null) web.loadUrl(url);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        web = new WebView(this);
        WebSettings ws = web.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setAllowFileAccess(true);
        ws.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        // APK asset mtimes are fixed (1980); drop any heuristically-cached old shell.
        try { web.clearCache(true); } catch (Exception ignored) {}
        web.addJavascriptInterface(new UpdateBridge(), "WaanUpdate");
        web.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame()) {
                    h.removeCallbacks(load);
                    h.postDelayed(load, 1200);
                }
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                if (request == null || request.getUrl() == null) return false;
                String u = request.getUrl().toString();
                if (u.startsWith("http://127.0.0.1:8765") || u.startsWith("https://127.0.0.1:8765")) {
                    return false;
                }
                // Open external links (GitHub release page) in browser.
                if (u.startsWith("https://") || u.startsWith("http://")) {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(u)));
                    } catch (Exception ignored) {}
                    return true;
                }
                return false;
            }
        });
        setContentView(web);

        Intent svc = new Intent(this, BotService.class);
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.O) {
            startForegroundService(svc);
        } else {
            startService(svc);
        }

        h.postDelayed(load, 1800);
    }

    private class UpdateBridge {
        @JavascriptInterface
        public String installApk(String path) {
            try {
                if (path == null) return "missing path";
                File f = new File(path);
                String p = f.getCanonicalPath();
                // Safety: only allow install from Downloads or WAAN app data.
                boolean allowed = p.startsWith("/storage/emulated/0/Download/")
                        || p.startsWith(getFilesDir().getCanonicalPath())
                        || p.startsWith(getCacheDir().getCanonicalPath());
                if (!allowed) return "blocked path";
                if (!f.exists()) return "file not found";
                final Uri uri = FileProvider.getUriForFile(MainActivity.this,
                        getPackageName() + ".fileprovider", f);
                runOnUiThread(new Runnable() {
                    @Override public void run() {
                        try {
                            Intent intent = new Intent(Intent.ACTION_VIEW);
                            intent.setDataAndType(uri, "application/vnd.android.package-archive");
                            intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                            startActivity(intent);
                        } catch (Exception e) {
                            Toast.makeText(MainActivity.this, "Install failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                        }
                    }
                });
                return "ok";
            } catch (ActivityNotFoundException e) {
                return "no installer activity";
            } catch (Exception e) {
                return "error: " + e.getMessage();
            }
        }

        @JavascriptInterface
        public String version() {
            try {
                return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
            } catch (Exception e) {
                return "unknown";
            }
        }
    }

    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }
}
