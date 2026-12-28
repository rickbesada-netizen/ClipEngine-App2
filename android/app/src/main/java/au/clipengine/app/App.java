package au.clipengine.app;

import android.app.Application;

import com.google.mlkit.common.MlKit;

public class App extends Application {
    @Override public void onCreate() {
        super.onCreate();
        Phone.app = this;
        try { MlKit.initialize(this); } catch (IllegalStateException alreadyDone) { /* the window's process does this by itself */ }
    }
}
