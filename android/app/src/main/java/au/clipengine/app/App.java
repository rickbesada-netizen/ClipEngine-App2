package au.clipengine.app;

import android.app.Application;

public class App extends Application {
    @Override public void onCreate() {
        super.onCreate();
        Phone.app = this;
    }
}
