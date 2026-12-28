package au.clipengine.app;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.provider.OpenableColumns;
import android.webkit.CookieManager;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.io.File;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** The window: Clip Engine's own page, served by the engine inside this phone. */
public class MainActivity extends Activity {
    private WebView web;
    private ValueCallback<Uri[]> picking;
    private final Handler ui = new Handler(Looper.getMainLooper());
    private boolean loaded;

    @SuppressLint("SetJavaScriptEnabled")
    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        Phone.activity = this;
        startForegroundService(new Intent(this, EngineService.class));
        if (Build.VERSION.SDK_INT >= 33) requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 1);
        else if (Build.VERSION.SDK_INT < 29) requestPermissions(new String[]{Manifest.permission.WRITE_EXTERNAL_STORAGE}, 1);

        web = new WebView(this);
        web.setBackgroundColor(getColor(R.color.ink));
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setTextZoom(100);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                if (ours(r.getUrl())) return false;
                open(r.getUrl());
                return true;
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                if (picking != null) picking.onReceiveValue(null);
                picking = cb;
                Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
                        .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, p.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
                List<String> types = new ArrayList<>();
                for (String t : p.getAcceptTypes()) if (t.contains("/")) types.add(t);
                if (types.contains("video/*")) types.add("application/zip");
                if (!types.isEmpty() && types.contains("video/*")) i.putExtra(Intent.EXTRA_MIME_TYPES, types.toArray(new String[0]));
                try { startActivityForResult(i, 7); }
                catch (ActivityNotFoundException e) { picking = null; Phone.toast("This phone has no file picker"); return false; }
                return true;
            }
        });
        web.setDownloadListener((u, agent, disposition, mime, size) -> download(u, disposition, mime));
        setContentView(web);
        web.loadDataWithBaseURL(null, page("Starting Clip Engine…", "The first start unpacks the video tools and takes up to a minute."), "text/html", "utf-8", null);
        if (state == null) receive(getIntent());
        waitForEngine();
    }

    private static String page(String title, String text) {
        return "<meta name=viewport content='width=device-width'><body style='background:#16202A;color:#E5EAEF;font:16px system-ui;display:flex;"
                + "flex-direction:column;justify-content:center;height:90vh;padding:0 28px'><h2 style='color:#F2C200;margin:0 0 8px'>" + title + "</h2><p style='margin:0'>"
                + text.replace("&", "&amp;").replace("<", "&lt;") + "</p>";
    }

    private void waitForEngine() {
        if (loaded || isDestroyed()) return;
        if (!Phone.failure.isEmpty()) {
            loaded = true;
            web.loadDataWithBaseURL(null, page("Clip Engine couldn't start", Phone.failure), "text/html", "utf-8", null);
        } else if (!Phone.url.isEmpty()) {
            loaded = true;
            CookieManager.getInstance().setCookie(Phone.url, "ce_key=" + Phone.key + "; Path=/; HttpOnly; SameSite=Strict");
            web.loadUrl(Phone.url);
        } else ui.postDelayed(this::waitForEngine, 300);
    }

    private static boolean ours(Uri u) { return !Phone.url.isEmpty() && u.toString().startsWith(Phone.url + "/"); }

    private void open(Uri u) {
        String scheme = String.valueOf(u.getScheme());
        if (!scheme.equals("https") && !scheme.equals("http")) return;
        try { startActivity(new Intent(Intent.ACTION_VIEW, u).addCategory(Intent.CATEGORY_BROWSABLE)); }
        catch (ActivityNotFoundException e) { Phone.toast("No app can open that link"); }
    }

    private void download(String url, String disposition, String mime) {
        if (!ours(Uri.parse(url))) return;
        String name = URLUtil.guessFileName(url, disposition, mime);
        new Thread(() -> {
            try {
                HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
                c.setRequestProperty("Cookie", "ce_key=" + Phone.key);
                boolean image = mime != null && mime.startsWith("image/");
                try (InputStream in = c.getInputStream()) {
                    Phone.save(in, name, mime, image ? Environment.DIRECTORY_PICTURES : Environment.DIRECTORY_DOWNLOADS, "Clip Engine");
                }
                Phone.toast(image ? "Saved to your gallery" : "Saved to Downloads");
            } catch (Exception e) { Phone.toast("Couldn't save it: " + e.getMessage()); }
        }).start();
    }

    /** Something shared from another app: a link, or one or more videos. */
    private void receive(Intent i) {
        if (i == null || i.getAction() == null || !i.getAction().startsWith("android.intent.action.SEND")) return;
        List<Uri> files = new ArrayList<>();
        ClipData cd = i.getClipData();
        if (cd != null) for (int k = 0; k < cd.getItemCount(); k++) if (cd.getItemAt(k).getUri() != null) files.add(cd.getItemAt(k).getUri());
        if (files.isEmpty() && i.getParcelableExtra(Intent.EXTRA_STREAM) instanceof Uri) files.add(i.getParcelableExtra(Intent.EXTRA_STREAM));
        files.removeIf(u -> !"content".equals(u.getScheme()) || String.valueOf(u.getAuthority()).startsWith(getPackageName()));
        String text = i.getStringExtra(Intent.EXTRA_TEXT);
        if (files.isEmpty() && text != null) {
            Matcher m = Pattern.compile("https?://\\S+").matcher(text);
            while (m.find()) Phone.inbox.add(m.group());
            collect();
            return;
        }
        if (files.isEmpty()) return;
        Phone.toast("Copying " + files.size() + " video" + (files.size() > 1 ? "s" : "") + " into Clip Engine…");
        new Thread(() -> {
            for (Uri u : files) {
                try (InputStream in = getContentResolver().openInputStream(u)) {
                    File dir = new File(getFilesDir(), "ClipEngine data/imports");
                    Files.createDirectories(dir.toPath());
                    String name = nameOf(u);
                    File f = new File(dir, name);
                    for (int k = 2; f.exists(); k++) f = new File(dir, k + " " + name);
                    Files.copy(in, f.toPath());
                    Phone.inbox.add(f.getPath());
                } catch (Exception e) { Phone.toast("Couldn't copy that video: " + e.getMessage()); }
            }
            runOnUiThread(this::collect);
        }).start();
    }

    private String nameOf(Uri u) {
        String n = null;
        try (Cursor c = getContentResolver().query(u, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (c != null && c.moveToFirst()) n = c.getString(0);
        } catch (Exception ignored) { }
        n = (n == null ? "video" : n).replaceAll("[^\\p{L}\\p{N} ._()-]", "").replaceAll("^\\.+", "").trim();
        if (n.isEmpty()) n = "video";
        return n.matches("(?i).*\\.(mp4|mov|mkv|webm|m4v|avi)") ? n : n + ".mp4";
    }

    private void collect() { if (web != null) web.evaluateJavascript("window.phoneInbox && phoneInbox()", null); }

    @Override protected void onNewIntent(Intent i) { super.onNewIntent(i); receive(i); }

    @Override protected void onActivityResult(int code, int result, Intent data) {
        if (code != 7 || picking == null) return;
        List<Uri> out = new ArrayList<>();
        if (result == RESULT_OK && data != null) {
            if (data.getClipData() != null) for (int k = 0; k < data.getClipData().getItemCount(); k++) out.add(data.getClipData().getItemAt(k).getUri());
            else if (data.getData() != null) out.add(data.getData());
        }
        picking.onReceiveValue(out.isEmpty() ? null : out.toArray(new Uri[0]));
        picking = null;
    }

    @Override protected void onStart() {
        super.onStart();
        Phone.activity = this;
        startForegroundService(new Intent(this, EngineService.class));
    }

    @Override protected void onStop() { if (Phone.activity == this) Phone.activity = null; super.onStop(); }

    @Override public void onBackPressed() { moveTaskToBack(true); }

    @Override protected void onDestroy() { ui.removeCallbacksAndMessages(null); if (web != null) web.destroy(); web = null; super.onDestroy(); }
}
