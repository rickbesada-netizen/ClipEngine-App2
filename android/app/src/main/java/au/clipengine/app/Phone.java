package au.clipengine.app;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.Application;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Rect;
import android.graphics.pdf.PdfRenderer;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelFileDescriptor;
import android.provider.MediaStore;
import android.widget.Toast;

import androidx.core.content.FileProvider;

import com.google.android.gms.tasks.Tasks;
import com.google.mlkit.vision.common.InputImage;
import com.google.mlkit.vision.face.Face;
import com.google.mlkit.vision.face.FaceDetection;
import com.google.mlkit.vision.face.FaceDetector;
import com.google.mlkit.vision.face.FaceDetectorOptions;
import com.google.mlkit.vision.text.Text;
import com.google.mlkit.vision.text.TextRecognition;
import com.google.mlkit.vision.text.TextRecognizer;
import com.google.mlkit.vision.text.latin.TextRecognizerOptions;

import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ConcurrentLinkedQueue;

/** What phone.py asks Android to do. Every method may be called from a background thread. */
@SuppressLint("StaticFieldLeak")
public final class Phone {
    static Application app;
    static volatile Activity activity;
    /** Set by phone.py once the page can be opened. */
    public static volatile String url = "", key = "", failure = "";
    static final ConcurrentLinkedQueue<String> inbox = new ConcurrentLinkedQueue<>();
    private static final Handler UI = new Handler(Looper.getMainLooper());

    private Phone() {}

    public static String filesDir() { return app.getFilesDir().getAbsolutePath(); }
    public static String cacheDir() { return app.getCacheDir().getAbsolutePath(); }
    public static String nativeDir() { return app.getApplicationInfo().nativeLibraryDir; }

    public static void ready(String u, String k) { key = k; url = u; }
    public static void failed(String why) { failure = why; }

    /** A link or file someone shared into the app; the page collects it. */
    public static String nextShared() { return inbox.poll(); }

    // ------------------------------------------------------------ faces and text (ML Kit, on the phone)
    private static FaceDetector faces;
    private static TextRecognizer reader;

    private static synchronized FaceDetector faceDetector() {
        if (faces == null) {
            faces = FaceDetection.getClient(new FaceDetectorOptions.Builder()
                    .setPerformanceMode(FaceDetectorOptions.PERFORMANCE_MODE_ACCURATE)
                    .setMinFaceSize(0.05f).build());
        }
        return faces;
    }

    private static float[] largestFace(Bitmap b) throws Exception {
        Rect best = null;
        for (Face f : Tasks.await(faceDetector().process(InputImage.fromBitmap(b, 0)))) {
            Rect r = f.getBoundingBox();
            if (best == null || r.width() * r.height() > best.width() * best.height()) best = r;
        }
        return best == null ? new float[0] : new float[]{best.left, best.top, best.width(), best.height()};
    }

    /** x, y, width, height of the largest face in raw RGBA pixels, or empty. */
    public static float[] face(byte[] rgba, int w, int h) throws Exception {
        Bitmap b = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        try {
            b.copyPixelsFromBuffer(ByteBuffer.wrap(rgba));
            return largestFace(b);
        } finally { b.recycle(); }
    }

    private static String readText(Bitmap b) throws Exception {
        synchronized (Phone.class) {
            if (reader == null) reader = TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS);
        }
        List<Text.Line> lines = new ArrayList<>();
        for (Text.TextBlock t : Tasks.await(reader.process(InputImage.fromBitmap(b, 0))).getTextBlocks()) lines.addAll(t.getLines());
        StringBuilder out = new StringBuilder();
        for (Text.Line l : lines) out.append(l.getText()).append('\n');
        return out.toString().trim();
    }

    public static String ocr(byte[] image) throws Exception {
        Bitmap b = BitmapFactory.decodeByteArray(image, 0, image.length);
        if (b == null) throw new IOException("That picture can't be opened");
        try { return readText(b); } finally { b.recycle(); }
    }

    public static String ocrPdfPage(String path, int page) throws Exception {
        try (ParcelFileDescriptor fd = ParcelFileDescriptor.open(new File(path), ParcelFileDescriptor.MODE_READ_ONLY);
             PdfRenderer pdf = new PdfRenderer(fd); PdfRenderer.Page p = pdf.openPage(page)) {
            float scale = Math.min(2.2f, 2600f / Math.max(p.getWidth(), p.getHeight()));
            Bitmap b = Bitmap.createBitmap(Math.max(32, (int) (p.getWidth() * scale)), Math.max(32, (int) (p.getHeight() * scale)), Bitmap.Config.ARGB_8888);
            b.eraseColor(0xFFFFFFFF);
            p.render(b, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY);
            try { return readText(b); } finally { b.recycle(); }
        }
    }

    // ------------------------------------------------------------ sharing and saving
    public static void toast(String text) { UI.post(() -> Toast.makeText(app, text, Toast.LENGTH_LONG).show()); }

    public static void copy(String text) {
        UI.post(() -> ((ClipboardManager) app.getSystemService(Context.CLIPBOARD_SERVICE)).setPrimaryClip(ClipData.newPlainText("Clip Engine", text)));
    }

    /** Opens Android's share sheet with the video. The caption is copied too, because most apps ignore shared text. */
    public static void share(String path, String caption) {
        copy(caption);
        UI.post(() -> {
            Uri u = FileProvider.getUriForFile(app, "au.clipengine.app.files", new File(path));
            Intent send = new Intent(Intent.ACTION_SEND).setType("video/mp4").putExtra(Intent.EXTRA_STREAM, u)
                    .putExtra(Intent.EXTRA_TEXT, caption).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            send.setClipData(ClipData.newRawUri("", u));
            Activity a = activity;
            Intent pick = Intent.createChooser(send, "Caption copied. Post clip to…");
            if (a != null) a.startActivity(pick);
            else app.startActivity(pick.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        });
    }

    public static void saveVideo(String path, String name, String folder) throws IOException {
        try (InputStream in = new FileInputStream(path)) { save(in, name, "video/mp4", Environment.DIRECTORY_MOVIES, folder); }
    }

    /** Puts a file where the gallery and other apps can see it, e.g. Movies/Clip Engine. */
    static void save(InputStream in, String name, String mime, String root, String folder) throws IOException {
        if (Build.VERSION.SDK_INT < 29) {
            File dir = new File(Environment.getExternalStoragePublicDirectory(root), folder);
            Files.createDirectories(dir.toPath());
            File f = new File(dir, name);
            Files.copy(in, f.toPath(), java.nio.file.StandardCopyOption.REPLACE_EXISTING);
            android.media.MediaScannerConnection.scanFile(app, new String[]{f.getPath()}, new String[]{mime}, null);
            return;
        }
        ContentValues v = new ContentValues();
        v.put(MediaStore.MediaColumns.DISPLAY_NAME, name);
        v.put(MediaStore.MediaColumns.MIME_TYPE, mime);
        v.put(MediaStore.MediaColumns.RELATIVE_PATH, root + "/" + folder);
        v.put(MediaStore.MediaColumns.IS_PENDING, 1);
        Uri table = mime.startsWith("video/") ? MediaStore.Video.Media.EXTERNAL_CONTENT_URI
                : mime.startsWith("image/") ? MediaStore.Images.Media.EXTERNAL_CONTENT_URI : MediaStore.Downloads.EXTERNAL_CONTENT_URI;
        Uri u = app.getContentResolver().insert(table, v);
        if (u == null) throw new IOException("Android wouldn't save the file");
        try (OutputStream out = app.getContentResolver().openOutputStream(u)) {
            byte[] buf = new byte[1 << 16];
            for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
        } catch (IOException e) {
            app.getContentResolver().delete(u, null, null);
            throw e;
        }
        v.clear();
        v.put(MediaStore.MediaColumns.IS_PENDING, 0);
        app.getContentResolver().update(u, v, null, null);
    }

    public static void signIn(String site) {
        Activity a = activity;
        if (a != null) UI.post(() -> a.startActivity(new Intent(a, SignInActivity.class).putExtra("site", site)));
    }
}
