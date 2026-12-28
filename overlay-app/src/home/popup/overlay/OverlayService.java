package home.popup.overlay;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.provider.Settings;
import android.util.DisplayMetrics;
import android.util.Log;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.view.animation.OvershootInterpolator;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Draws text bubbles over whatever is on screen. A tiny HTTP server takes the requests:
 *
 *   GET  /        status
 *   POST /notify  {"message": "...", "title": "...", "source": "...", "duration": seconds, "corner": "top_start",
 *                  "width": 0.45, "textSize": 17, "bg": "#E6141A26", "fg": "#FFFFFF", "accent": "#FFD54F"}
 *                 only title or message is required; bubbles are shown one after the other
 *                 "flash": 2 (0-20) blinks a frame around the whole screen that many times as the bubble appears,
 *                 "flashColor" (default: the accent colour): to catch the eye of someone looking away;
 *                 "flashMs": 800 (350-2000) how long one blink takes, "flashWidth": 9 (2-40) the frame's thickness in dp
 *                 "x": 0.3, "y": 0.4 (0-1, where the bubble's centre goes) makes it a floating label: shown at once
 *                 beside whatever else is up (at most 4), never queued, and "fadeMs": 1800 (100-5000) is how slowly
 *                 it fades out after "duration": for a short label near the action that must not stay in the way
 *   POST /clear   remove the bubbles on screen and everything queued
 *
 * The window exists only while a bubble is visible, so nothing sits on top of the video in between.
 */
public class OverlayService extends Service {
    static final String TAG = "PopupOverlay";
    static final int PORT = 5001;
    /** Only these senders may post; loopback is always allowed. The list is in Senders.java, which build.sh writes
     *  from senders.txt (one address per line). */
    static final String[] ALLOWED = Senders.ALLOWED;

    static final class Bubble {
        String title, message, source, corner;
        long ms;
        float width, size;
        int bg, fg, accent, flash, flashColor, flashMs, flashWidth, fadeMs;
        float x = -1, y = -1;          // 0-1: a floating label centred there; -1: a normal bubble in its corner
    }

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ArrayDeque<Bubble> queue = new ArrayDeque<>();
    private final ArrayList<View> floats = new ArrayList<>();
    private final ExecutorService pool = Executors.newFixedThreadPool(4);
    private WindowManager wm;
    private View current, flashView;
    private boolean fading;
    private volatile int shown, queued;
    private volatile boolean listening, stopped;
    private volatile String lastError = "";
    private volatile ServerSocket ss;

    @Override public IBinder onBind(Intent i) { return null; }

    @Override public void onCreate() {
        super.onCreate();
        wm = (WindowManager) getSystemService(WINDOW_SERVICE);
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel("svc", "Pop-up overlay", NotificationManager.IMPORTANCE_MIN));
        startForeground(1, new Notification.Builder(this, "svc").setContentTitle("Pop-up overlay")
                .setContentText("listening on port " + PORT).setSmallIcon(android.R.drawable.ic_dialog_info).build());
        Thread t = new Thread(this::serve, "http");
        t.setDaemon(true);
        t.start();
    }

    @Override public int onStartCommand(Intent i, int flags, int id) { return START_STICKY; }

    @Override public void onDestroy() {
        stopped = true;
        try { if (ss != null) ss.close(); } catch (IOException e) { }
        pool.shutdownNow();
        ui.removeCallbacksAndMessages(null);
        if (current != null) try { wm.removeViewImmediate(current); } catch (Exception e) { }
        removeFloats();
        removeFlash();
        super.onDestroy();
    }

    // ---------------------------------------------------------------- bubbles (main thread)

    private int dp(float v) { return Math.round(v * getResources().getDisplayMetrics().density); }

    /** A floating label: up at once at its own spot, beside the queue's bubble, and fades out slowly on its own. */
    private void showFloat(Bubble b) {
        try {
            while (floats.size() >= 4) removeFloat(floats.get(0));
            final FrameLayout root = build(b);
            wm.addView(root, params(b, root));
            floats.add(root);
            final View box = root.getChildAt(0);
            box.setAlpha(0f);
            box.animate().alpha(1f).setDuration(180).start();
            shown++;
            lastError = "";
            ui.postDelayed(() -> { if (floats.contains(root)) box.animate().alpha(0f).setDuration(b.fadeMs).start(); }, b.ms);
            ui.postDelayed(() -> removeFloat(root), b.ms + b.fadeMs + 40);
        } catch (Exception e) {
            lastError = "show: " + e;
            Log.e(TAG, "cannot show label", e);
        }
    }

    private void removeFloat(View v) {
        if (floats.remove(v)) try { wm.removeViewImmediate(v); } catch (Exception e) { }
    }

    private void removeFloats() {
        for (View v : new ArrayList<>(floats)) removeFloat(v);
    }

    private void enqueue(Bubble b) {
        if (b.x >= 0 && b.y >= 0) { showFloat(b); return; }
        queue.add(b);
        queued = queue.size();
        if (current == null) next();
    }

    private final Runnable hide = () -> dismiss(false);

    private void next() {
        Bubble b = queue.poll();
        queued = queue.size();
        if (b == null) return;
        try {
            FrameLayout root = build(b);
            wm.addView(root, params(b, root));
            current = root;
            View box = root.getChildAt(0);
            box.setAlpha(0f);
            box.setScaleX(0.86f);
            box.setScaleY(0.86f);
            box.animate().alpha(1f).scaleX(1f).scaleY(1f).setDuration(280).setInterpolator(new OvershootInterpolator(1.8f)).start();
            shown++;
            lastError = "";
            ui.postDelayed(hide, b.ms);
            flash(b.flash, b.flashColor, b.flashMs, b.flashWidth);
        } catch (Exception e) {            // usually: draw-over-apps permission missing
            lastError = "show: " + e;
            Log.e(TAG, "cannot show bubble", e);
            current = null;
            queue.clear();
            queued = 0;
        }
    }

    private void dismiss(boolean all) {
        ui.removeCallbacks(hide);
        if (all) {
            queue.clear();
            queued = 0;
            removeFlash();
            removeFloats();
        }
        final View v = current;
        if (v == null || fading) return;
        fading = true;
        ((FrameLayout) v).getChildAt(0).animate().alpha(0f).setDuration(220).start();
        ui.postDelayed(() -> {
            try { wm.removeViewImmediate(v); } catch (Exception e) { }
            current = null;
            fading = false;
            ui.postDelayed(this::startNext, 250);
        }, 240);
    }

    private void startNext() { if (current == null) next(); }

    /** A frame around the whole screen that blinks `times` times; its window is removed afterwards. */
    private void flash(int times, int color, int ms, int width) {
        if (times <= 0) return;
        removeFlash();
        final View v = new View(this);
        GradientDrawable g = new GradientDrawable();
        g.setColor(Color.TRANSPARENT);
        g.setStroke(dp(width), color);
        v.setBackground(g);
        v.setAlpha(0f);
        WindowManager.LayoutParams p = new WindowManager.LayoutParams(
                WindowManager.LayoutParams.MATCH_PARENT, WindowManager.LayoutParams.MATCH_PARENT,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                PixelFormat.TRANSLUCENT);
        p.setTitle("popup-overlay-flash");
        try {
            wm.addView(v, p);
        } catch (Exception e) {
            lastError = "flash: " + e;
            Log.e(TAG, "cannot show the flash", e);
            return;
        }
        flashView = v;
        final long step = ms;                       // per blink at 800 ms: 140 ms in, held to 480 ms, 300 ms out
        final long in = step * 140 / 800, hold = step * 480 / 800, out = step * 300 / 800;
        for (int i = 0; i < times; i++) {
            ui.postDelayed(() -> { if (flashView == v) v.animate().alpha(1f).setDuration(in).start(); }, i * step);
            ui.postDelayed(() -> { if (flashView == v) v.animate().alpha(0f).setDuration(out).start(); }, i * step + hold);
        }
        ui.postDelayed(() -> { if (flashView == v) removeFlash(); }, times * step + 100);
    }

    private void removeFlash() {
        View v = flashView;
        flashView = null;
        if (v != null) try { wm.removeViewImmediate(v); } catch (Exception e) { }
    }

    private FrameLayout build(Bubble b) {
        DisplayMetrics dm = new DisplayMetrics();
        wm.getDefaultDisplay().getRealMetrics(dm);
        int padH = dp(18), padV = dp(13), maxText = Math.round(dm.widthPixels * b.width) - 2 * padH;

        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(padH, padV, padH, padV);
        GradientDrawable g = new GradientDrawable();
        g.setColor(b.bg);
        g.setCornerRadius(dp(16));
        g.setStroke(dp(2), b.accent);
        box.setBackground(g);

        if (!b.title.isEmpty()) box.addView(text(b.title, b.accent, b.size + 1, true, maxText), lp(0));
        if (!b.message.isEmpty()) {
            TextView m = text(b.message, b.fg, b.size, false, maxText);
            m.setLineSpacing(0f, 1.12f);
            box.addView(m, lp(b.title.isEmpty() ? 0 : dp(4)));
        }
        if (!b.source.isEmpty()) box.addView(text(b.source, (b.fg & 0x00FFFFFF) | 0xA0000000, b.size * 0.72f, false, maxText), lp(dp(6)));

        FrameLayout root = new FrameLayout(this);      // padding leaves room for the pop-in overshoot
        int pad = dp(12);
        root.setPadding(pad, pad, pad, pad);
        root.setClipChildren(false);
        root.setClipToPadding(false);
        root.addView(box, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, FrameLayout.LayoutParams.WRAP_CONTENT));
        return root;
    }

    private TextView text(String s, int color, float sp, boolean bold, int maxWidth) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextColor(color);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp);
        if (bold) t.setTypeface(Typeface.DEFAULT_BOLD);
        t.setMaxWidth(maxWidth);
        t.setShadowLayer(dp(2), 0f, dp(1), 0xE6000000);   // keeps the text readable on a see-through bubble over a bright picture
        return t;
    }

    private static LinearLayout.LayoutParams lp(int top) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        p.topMargin = top;
        return p;
    }

    private WindowManager.LayoutParams params(Bubble b, View root) {
        int pad = root.getPaddingLeft();
        DisplayMetrics dm = new DisplayMetrics();
        wm.getDefaultDisplay().getRealMetrics(dm);
        WindowManager.LayoutParams p = new WindowManager.LayoutParams(
                WindowManager.LayoutParams.WRAP_CONTENT, WindowManager.LayoutParams.WRAP_CONTENT,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                PixelFormat.TRANSLUCENT);
        p.setTitle("popup-overlay");
        if (b.x >= 0 && b.y >= 0) {                     // a floating label: its centre at (x, y), kept on the screen
            root.measure(View.MeasureSpec.makeMeasureSpec(0, View.MeasureSpec.UNSPECIFIED), View.MeasureSpec.makeMeasureSpec(0, View.MeasureSpec.UNSPECIFIED));
            int w = root.getMeasuredWidth(), h = root.getMeasuredHeight();
            p.gravity = Gravity.TOP | Gravity.LEFT;
            p.x = Math.max(0, Math.min(dm.widthPixels - w, Math.round(dm.widthPixels * b.x - w / 2f)));
            p.y = Math.max(0, Math.min(dm.heightPixels - h, Math.round(dm.heightPixels * b.y - h / 2f)));
            return p;
        }
        String c = b.corner;
        int g = c.startsWith("bottom") ? Gravity.BOTTOM : c.equals("center") ? Gravity.CENTER_VERTICAL : Gravity.TOP;
        g |= c.endsWith("_end") ? Gravity.RIGHT : (c.endsWith("_center") || c.equals("center")) ? Gravity.CENTER_HORIZONTAL : Gravity.LEFT;
        p.gravity = g;
        p.x = (g & Gravity.CENTER_HORIZONTAL) == Gravity.CENTER_HORIZONTAL ? 0 : Math.max(0, Math.round(dm.widthPixels * 0.03f) - pad);
        p.y = c.equals("center") ? 0 : Math.max(0, Math.round(dm.heightPixels * 0.045f) - pad);
        return p;
    }

    // ---------------------------------------------------------------- requests

    private static float clamp(double v, double lo, double hi) { return (float) Math.max(lo, Math.min(hi, v)); }

    private static int color(String s, int fallback) {
        try { return s.isEmpty() ? fallback : Color.parseColor(s); } catch (Exception e) { return fallback; }
    }

    private static Bubble parse(JSONObject o) {
        Bubble b = new Bubble();
        b.title = o.optString("title", "").trim();
        b.message = o.optString("message", "").trim();
        b.source = o.optString("source", "").trim();
        if (b.title.isEmpty() && b.message.isEmpty()) return null;
        b.corner = o.optString("corner", "top_start");
        b.width = clamp(o.optDouble("width", 0.45), 0.15, 0.94);
        b.size = clamp(o.optDouble("textSize", 17), 10, 40);
        double d = o.optDouble("duration", 0);
        if (!(d > 0)) d = Math.max(6, Math.min(20, 3 + (b.title.length() + b.message.length()) / 14.0));
        b.ms = (long) (clamp(d, 1, 120) * 1000);
        b.bg = color(o.optString("bg", ""), 0xE6141A26);
        b.fg = color(o.optString("fg", ""), 0xFFFFFFFF);
        b.accent = color(o.optString("accent", ""), 0xFFFFD54F);
        b.flash = (int) clamp(o.optDouble("flash", 0), 0, 20);
        b.flashMs = (int) clamp(o.optDouble("flashMs", 800), 350, 2000);     // never faster than about 3 blinks a second
        b.flashWidth = (int) clamp(o.optDouble("flashWidth", 9), 2, 40);
        if (o.has("x") && o.has("y")) {
            b.x = clamp(o.optDouble("x", 0.5), 0, 1);
            b.y = clamp(o.optDouble("y", 0.5), 0, 1);
        }
        b.fadeMs = (int) clamp(o.optDouble("fadeMs", 1800), 100, 5000);
        b.flashColor = color(o.optString("flashColor", ""), b.accent | 0xFF000000);
        return b;
    }

    private void serve() {
        while (!stopped) {
            try (ServerSocket s = new ServerSocket()) {
                s.setReuseAddress(true);
                s.bind(new InetSocketAddress(PORT), 16);
                ss = s;
                listening = true;
                Log.i(TAG, "listening on " + PORT);
                while (!stopped) {
                    final Socket c = s.accept();
                    pool.execute(() -> handle(c));
                }
            } catch (Exception e) {
                listening = false;
                if (!stopped) {
                    lastError = "listen: " + e;
                    Log.w(TAG, "listen failed, retrying", e);
                }
            }
            try { Thread.sleep(5000); } catch (InterruptedException e) { return; }
        }
    }

    private static boolean allowed(InetAddress a) {
        if (a.isLoopbackAddress()) return true;
        for (String s : ALLOWED) if (s.equals(a.getHostAddress())) return true;
        return false;
    }

    private void handle(Socket socket) {
        try (Socket s = socket) {
            s.setSoTimeout(5000);
            InputStream in = new BufferedInputStream(s.getInputStream());
            OutputStream out = s.getOutputStream();
            ByteArrayOutputStream head = new ByteArrayOutputStream();
            int c, nl = 0;
            while (head.size() < 16384 && (c = in.read()) != -1) {
                head.write(c);
                if (c == '\n') { if (++nl == 2) break; } else if (c != '\r') nl = 0;
            }
            String[] lines = head.toString("ISO-8859-1").split("\r?\n");
            String[] rl = lines[0].split(" ");
            if (rl.length < 2) return;
            String method = rl[0], path = rl[1];
            int q = path.indexOf('?');
            if (q >= 0) path = path.substring(0, q);
            int len = 0;
            for (int i = 1; i < lines.length; i++)
                if (lines[i].toLowerCase().startsWith("content-length:")) len = Integer.parseInt(lines[i].substring(15).trim());

            if (!allowed(s.getInetAddress())) {
                Log.w(TAG, "refused " + s.getInetAddress().getHostAddress());
                reply(out, 403, new JSONObject().put("error", "sender not allowed").put("peer", s.getInetAddress().getHostAddress()));
                return;
            }
            if (len < 0 || len > 262144) {
                reply(out, 413, new JSONObject().put("error", "body too large"));
                return;
            }
            byte[] body = new byte[len];
            for (int got = 0, n; got < len; got += n) if ((n = in.read(body, got, len - got)) < 0) return;

            if (method.equals("GET") && (path.equals("/") || path.equals("/status"))) {
                DisplayMetrics dm = new DisplayMetrics();
                wm.getDefaultDisplay().getRealMetrics(dm);
                reply(out, 200, new JSONObject().put("app", "popup-overlay")
                        .put("version", getPackageManager().getPackageInfo(getPackageName(), 0).versionName)
                        .put("screen", dm.widthPixels + "x" + dm.heightPixels).put("density", dm.density)
                        .put("overlayAllowed", Settings.canDrawOverlays(this))
                        .put("shown", shown).put("queued", queued).put("lastError", lastError));
            } else if (method.equals("POST") && path.equals("/notify")) {
                final Bubble b;
                try {
                    b = parse(new JSONObject(new String(body, StandardCharsets.UTF_8)));
                } catch (Exception e) {
                    reply(out, 400, new JSONObject().put("error", "bad JSON: " + e.getMessage()));
                    return;
                }
                if (b == null) {
                    reply(out, 400, new JSONObject().put("error", "title or message is required"));
                    return;
                }
                ui.post(() -> enqueue(b));
                reply(out, 200, new JSONObject().put("ok", true).put("overlayAllowed", Settings.canDrawOverlays(this)));
            } else if (method.equals("POST") && path.equals("/clear")) {
                ui.post(() -> dismiss(true));
                reply(out, 200, new JSONObject().put("ok", true));
            } else {
                reply(out, 404, new JSONObject().put("error", "unknown: " + method + " " + path));
            }
        } catch (Exception e) {
            Log.w(TAG, "request failed: " + e);
        }
    }

    private static void reply(OutputStream out, int code, JSONObject o) throws IOException {
        byte[] b = o.toString().getBytes(StandardCharsets.UTF_8);
        out.write(("HTTP/1.1 " + code + (code == 200 ? " OK" : " Error") + "\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: "
                + b.length + "\r\nConnection: close\r\n\r\n").getBytes(StandardCharsets.ISO_8859_1));
        out.write(b);
        out.flush();
    }
}
