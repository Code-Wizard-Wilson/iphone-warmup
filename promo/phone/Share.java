import android.content.ClipData;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;

import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Arrays;

/**
 * Opens several pictures in one app, as the gallery's "Share" button does.
 *
 * The phone's own "am" command can pass one picture only. Started over adb by app_process:
 *   Share [--user NUMBER] PACKAGE content://... content://...
 * The number is the Android user where a clone of the app lives.
 * Prints "opened", or "failed: reason".
 */
public final class Share {
    private static final int CURRENT_USER = -2;
    private static int user = CURRENT_USER;

    public static void main(String[] args) {
        try {
            if (args[0].equals("--user")) {
                user = Integer.parseInt(args[1]);
                args = Arrays.copyOfRange(args, 2, args.length);
            }
            int result = open(args, true);
            System.out.println(result >= 0 && result < 100 ? "opened" : "failed: code " + result);
        } catch (Throwable problem) {
            System.out.println("failed: " + problem);
        }
        System.exit(0);
    }

    private static int open(String[] args, boolean lend) throws Throwable {
        ArrayList<Uri> pictures = new ArrayList<>();
        ClipData clip = null;
        for (int i = 1; i < args.length; i++) {
            Uri picture = Uri.parse(args[i]);
            pictures.add(picture);
            if (clip == null) {
                clip = ClipData.newRawUri(null, picture);
            } else {
                clip.addItem(new ClipData.Item(picture));
            }
        }
        Intent intent = new Intent(Intent.ACTION_SEND_MULTIPLE);
        intent.setType("image/png");
        intent.setPackage(args[0]);
        intent.putParcelableArrayListExtra(Intent.EXTRA_STREAM, pictures);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        if (lend) {
            intent.setClipData(clip);
            intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        }
        try {
            return start(intent);
        } catch (InvocationTargetException wrapped) {
            if (lend && wrapped.getCause() instanceof SecurityException) {
                // Not every phone lets adb lend a picture. An app that may see the gallery opens it anyway.
                return open(args, false);
            }
            throw wrapped.getCause();
        }
    }

    private static int start(Intent intent) throws Exception {
        Object manager;
        try {
            manager = Class.forName("android.app.ActivityManager").getMethod("getService").invoke(null);
        } catch (NoSuchMethodException old) {
            manager = Class.forName("android.app.ActivityManagerNative").getMethod("getDefault").invoke(null);
        }
        Method start = manager.getClass().getMethod("startActivityAsUser",
                Class.forName("android.app.IApplicationThread"), String.class, Intent.class, String.class,
                Class.forName("android.os.IBinder"), String.class, int.class, int.class,
                Class.forName("android.app.ProfilerInfo"), Bundle.class, int.class);
        return (int) start.invoke(manager, null, "com.android.shell", intent, intent.getType(),
                null, null, 0, 0, null, null, user);
    }
}
