package au.clipengine.app;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.os.Bundle;
import android.view.Menu;
import android.view.MenuItem;
import android.webkit.CookieManager;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/** Signs in to a site on the site's own page, then keeps its cookies on this phone so downloads work. */
public class SignInActivity extends Activity {
    private String site;

    @SuppressLint("SetJavaScriptEnabled")
    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        site = getIntent().getStringExtra("site");
        setTitle("Sign in, then press Done");
        WebView w = new WebView(this);
        w.getSettings().setJavaScriptEnabled(true);
        w.getSettings().setDomStorageEnabled(true);
        w.setWebViewClient(new WebViewClient() {
            @Override public void onPageFinished(WebView v, String url) {
                if (getActionBar() != null) getActionBar().setSubtitle(android.net.Uri.parse(url).getHost());
            }
        });
        setContentView(w);
        w.loadUrl("https://www." + site + "/");
    }

    @Override public boolean onCreateOptionsMenu(Menu m) {
        m.add("Done").setShowAsAction(MenuItem.SHOW_AS_ACTION_ALWAYS);
        return true;
    }

    @Override public boolean onOptionsItemSelected(MenuItem i) {
        CookieManager.getInstance().flush();
        String jar = CookieManager.getInstance().getCookie("https://www." + site + "/");
        StringBuilder out = new StringBuilder("# Netscape HTTP Cookie File\n");
        long expires = System.currentTimeMillis() / 1000 + 180L * 86400;
        if (jar != null) for (String c : jar.split("; ")) {
            int eq = c.indexOf('=');
            if (eq > 0) out.append('.').append(site).append("\tTRUE\t/\tTRUE\t").append(expires).append('\t')
                    .append(c, 0, eq).append('\t').append(c.substring(eq + 1)).append('\n');
        }
        try {
            Files.write(new File(getFilesDir(), "cookies-" + site + ".txt").toPath(), out.toString().getBytes(StandardCharsets.UTF_8));
            Phone.toast("Sign-in saved on this phone. Press Retry on the video.");
        } catch (Exception e) { Phone.toast("Couldn't save the sign-in: " + e.getMessage()); }
        finish();
        return true;
    }
}
