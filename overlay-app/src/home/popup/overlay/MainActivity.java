package home.popup.overlay;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.provider.Settings;
import android.widget.TextView;

/** Status screen. Opening it also starts the service (and takes the app out of Android's "stopped" state). */
public class MainActivity extends Activity {
    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        startForegroundService(new Intent(this, OverlayService.class));
        String ver = "?";
        try { ver = getPackageManager().getPackageInfo(getPackageName(), 0).versionName; } catch (Exception e) { }
        TextView t = new TextView(this);
        int p = (int) (48 * getResources().getDisplayMetrics().density);
        t.setPadding(p, p, p, p);
        t.setTextSize(20);
        t.setText("Pop-up Overlay " + ver + "\n\nListening on port " + OverlayService.PORT + "  (POST /notify, POST /clear, GET /)\n"
                + "Draw-over-apps permission: " + (Settings.canDrawOverlays(this) ? "granted"
                : "NOT granted. Run:\n  adb shell appops set " + getPackageName() + " SYSTEM_ALERT_WINDOW allow")
                + "\n\nPress BACK to leave. The service keeps running.");
        setContentView(t);
    }
}
