package au.clipengine.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/** Keeps Clip Engine alive while clips are being made, also with the screen off or another app open. */
public class EngineService extends Service {
    private static boolean started;       // the engine runs once per process
    private static volatile PyObject phone;
    private Thread watch;
    private PowerManager.WakeLock wake;
    private String shown = "";

    @Override public IBinder onBind(Intent i) { return null; }

    private Notification note(String text, int percent) {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = new Notification.Builder(this, "work").setSmallIcon(R.drawable.ic_note).setContentTitle("Clip Engine")
                .setContentText(text).setContentIntent(open).setOngoing(true).setOnlyAlertOnce(true);
        if (percent >= 0) b.setProgress(100, percent, false);
        return b.build();
    }

    @Override public int onStartCommand(Intent intent, int flags, int id) {
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel("work", "Making clips", NotificationManager.IMPORTANCE_LOW));
        nm.createNotificationChannel(new NotificationChannel("done", "Clips ready", NotificationManager.IMPORTANCE_DEFAULT));
        Notification n = note("Ready", -1);
        if (Build.VERSION.SDK_INT >= 34) startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        else startForeground(1, n);
        startEngine();
        if (watch == null) {
            watch = new Thread(this::watch, "watch");
            watch.start();
        }
        return START_STICKY;  // if Android ever closes the engine, bring it back and carry on
    }

    private void startEngine() {
        synchronized (EngineService.class) {
            if (started) return;
            started = true;
        }
        File failure = new File(getFilesDir(), "failure");
        failure.delete();
        new Thread(() -> {
            try {
                if (!Python.isStarted()) Python.start(new AndroidPlatform(Phone.app));
                PyObject m = Python.getInstance().getModule("phone");
                phone = m;
                m.callAttr("main");
            } catch (Throwable e) {
                Log.e("ClipEngine", "engine stopped", e);
                try { Files.write(failure.toPath(), String.valueOf(e.getMessage()).getBytes(StandardCharsets.UTF_8)); }
                catch (IOException ignored) { }
            }
        }, "engine").start();
    }

    /** Shows progress in the notification, holds the processor awake during jobs, and stops when there is nothing to do. */
    private void watch() {
        long idleSince = System.currentTimeMillis();
        boolean wasBusy = false;
        try {
            while (!Thread.interrupted()) {
                Thread.sleep(2000);
                boolean busy = false;
                String text = "Ready";
                int pct = -1;
                PyObject m = phone;
                if (m != null) {
                    String[] s = m.callAttr("status").toString().split("\\|", 3);
                    busy = s[0].equals("1");
                    if (busy) { pct = Integer.parseInt(s[1]); text = s[2]; }
                    else if (wasBusy && !Phone.windowOpen()) {
                        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
                        getSystemService(NotificationManager.class).notify(2, new Notification.Builder(this, "done").setSmallIcon(R.drawable.ic_note)
                                .setContentTitle("Clip Engine has finished").setContentText(s[2]).setContentIntent(open).setAutoCancel(true).build());
                    }
                }
                wasBusy = busy;
                hold(busy);
                if (!(text + pct).equals(shown)) {
                    shown = text + pct;
                    getSystemService(NotificationManager.class).notify(1, note(text, pct));
                }
                if (busy || Phone.windowOpen()) idleSince = System.currentTimeMillis();
                else if (System.currentTimeMillis() - idleSince > 10 * 60_000) { stopSelf(); return; }
            }
        } catch (InterruptedException ignored) {
        } finally { hold(false); }
    }

    private synchronized void hold(boolean on) {
        if (on && wake == null) {
            wake = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ClipEngine:clips");
            wake.acquire(12 * 3600_000L);
        } else if (!on && wake != null) {
            if (wake.isHeld()) wake.release();
            wake = null;
        }
    }

    @Override public void onDestroy() {
        if (watch != null) watch.interrupt();
        super.onDestroy();
    }
}
