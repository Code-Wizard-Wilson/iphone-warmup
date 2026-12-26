import android.content.ClipData;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;

import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Arrays;

/**
 * Opens a video or several pictures in one app, as the gallery's "Share" button does.
 *
 * The phone's own "am" command can pass one picture only. Started over adb by app_process:
 *   Share [--type TYPE] [--to CLASS] [--user NUMBER] PACKAGE content://... content://...
 * The class is the part of the app that takes files: without it Android may ask which part to use.
 * The number is the Android user where a clone of the app lives.
 * Prints "opened", or "failed: reason".
 */
public final class Share {
    private static final int CURRENT_USER = -2;
    private static int user = CURRENT_USER;
    private static String type = "image/png";
    private static String to;

    public static void main(String[] args) {
        try {
            int at = 0;
            for (; args[at].startsWith("--"); at += 2) {
                if (args[at].equals("--user")) {
                    user = Integer.parseInt(args[at + 1]);
                } else if (args[at].equals("--type")) {
                    type = args[at + 1];
                } else if (args[at].equals("--to")) {
                    to = args[at + 1];
                }
            }
            args = Arrays.copyOfRange(args, at, args.length);
            int result = open(args, true);
            if (to != null && !opened(result)) {
                // The class has another name in this version. Android will find it, or ask.
                to = null;
                result = open(args, true);
            }
            System.out.println(opened(result) ? "opened" : "failed: code " + result);
        } catch (Throwable problem) {
            System.out.println("failed: " + problem);
        }
        System.exit(0);
    }

    private static boolean opened(int result) {
        return result >= 0 && result < 100;
    }

    private static int open(String[] args, boolean lend) throws Throwable {
        ArrayList<Uri> files = new ArrayList<>();
        ClipData clip = null;
        for (int i = 1; i < args.length; i++) {
            Uri file = Uri.parse(args[i]);
            files.add(file);
            if (clip == null) {
                clip = ClipData.newRawUri(null, file);
            } else {
                clip.addItem(new ClipData.Item(file));
            }
        }
        Intent intent;
        if (type.startsWith("video/")) {
            intent = new Intent(Intent.ACTION_SEND);
            intent.putExtra(Intent.EXTRA_STREAM, files.get(0));
        } else {
            intent = new Intent(Intent.ACTION_SEND_MULTIPLE);
            intent.putParcelableArrayListExtra(Intent.EXTRA_STREAM, files);
        }
        intent.setType(type);
        intent.setPackage(args[0]);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        if (to != null) {
            intent.setClassName(args[0], to);
            // Without this TikTok may only bring its last screen back and forget about the file.
            intent.addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP);
        }
        if (lend) {
            intent.setClipData(clip);
            intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        }
        try {
            return start(intent);
        } catch (InvocationTargetException wrapped) {
            if (lend && wrapped.getCause() instanceof SecurityException) {
                // Not every phone lets adb lend a file. An app that may see the gallery opens it anyway.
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
