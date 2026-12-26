import android.app.UiAutomation;
import android.accessibilityservice.AccessibilityServiceInfo;
import android.graphics.Rect;
import android.os.Bundle;
import android.os.HandlerThread;
import android.os.Looper;
import android.view.accessibility.AccessibilityNodeInfo;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.lang.reflect.Constructor;
import java.nio.charset.StandardCharsets;

/**
 * Tells what is on the screen: texts, buttons and where they are.
 *
 * The phone has "uiautomator dump" for that, but it waits for the screen to calm down
 * and gives up when a video or a running line is on it. This one does not wait.
 *
 * Started over adb by app_process. Reads one command per line and answers with one line of JSON:
 *   dump         all visible nodes of the current window
 *   type TEXT    puts the text (a JSON string) into the focused field
 */
public final class Reader {
    private static final int MAX_NODES = 3000;

    public static void main(String[] args) throws Exception {
        PrintStream out = new PrintStream(System.out, true, "UTF-8");
        UiAutomation ui;
        AccessibilityServiceInfo info;
        try {
            ui = connect();
            info = ui.getServiceInfo();
            info.flags |= AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS
                    | AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS;
            ui.setServiceInfo(info);
        } catch (Throwable problem) {
            Throwable cause = problem.getCause() != null ? problem.getCause() : problem;
            out.println(new JSONObject().put("error", String.valueOf(cause)));
            System.exit(1);
            return;
        }
        out.println(new JSONObject().put("ready", true));
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        String line;
        while ((line = in.readLine()) != null) {
            JSONObject answer = new JSONObject();
            try {
                if (line.equals("dump")) {
                    // Also drops the cache of nodes, which can lag behind a fast scroll.
                    ui.setServiceInfo(info);
                    AccessibilityNodeInfo root = ui.getRootInActiveWindow();
                    JSONArray nodes = new JSONArray();
                    if (root != null) {
                        answer.put("package", String.valueOf(root.getPackageName()));
                        collect(root, nodes);
                    }
                    answer.put("nodes", nodes);
                } else if (line.startsWith("type ")) {
                    answer.put("done", type(ui, new JSONArray("[" + line.substring(5) + "]").getString(0)));
                }
            } catch (Throwable problem) {
                answer = new JSONObject().put("error", String.valueOf(problem));
            }
            out.println(answer);
        }
        System.exit(0);
    }

    /** The same steps as the phone's own uiautomator command takes. */
    private static UiAutomation connect() throws Exception {
        HandlerThread thread = new HandlerThread("reader");
        thread.start();
        Class<?> type = Class.forName("android.app.IUiAutomationConnection");
        Object connection = Class.forName("android.app.UiAutomationConnection").getDeclaredConstructor().newInstance();
        Constructor<UiAutomation> make = UiAutomation.class.getDeclaredConstructor(Looper.class, type);
        make.setAccessible(true);
        UiAutomation ui = make.newInstance(thread.getLooper(), connection);
        try {
            // Leaves TalkBack and other accessibility services working.
            UiAutomation.class.getMethod("connect", int.class)
                    .invoke(ui, UiAutomation.FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
        } catch (NoSuchMethodException old) {
            UiAutomation.class.getMethod("connect").invoke(ui);
        }
        return ui;
    }

    private static void collect(AccessibilityNodeInfo node, JSONArray nodes) throws Exception {
        if (node == null || nodes.length() >= MAX_NODES || !node.isVisibleToUser()) {
            return;
        }
        Rect box = new Rect();
        node.getBoundsInScreen(box);
        String id = node.getViewIdResourceName();
        JSONObject one = new JSONObject();
        put(one, "id", id == null ? null : id.substring(id.indexOf('/') + 1));
        put(one, "text", node.getText());
        put(one, "desc", node.getContentDescription());
        if (one.length() > 0 || node.isClickable() || node.isEditable()) {
            put(one, "class", node.getClassName());
            one.put("box", new JSONArray().put(box.left).put(box.top).put(box.right).put(box.bottom));
            if (node.isClickable()) one.put("click", true);
            if (node.isSelected() || node.isChecked()) one.put("on", true);
            if (node.isEditable()) one.put("edit", true);
            if (node.isFocused()) one.put("focus", true);
            nodes.put(one);
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            collect(node.getChild(i), nodes);
        }
    }

    private static void put(JSONObject to, String name, CharSequence value) throws Exception {
        if (value != null && value.length() > 0) {
            to.put(name, value.length() > 2000 ? value.toString().substring(0, 2000) : value.toString());
        }
    }

    private static boolean type(UiAutomation ui, String text) {
        AccessibilityNodeInfo field = ui.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
        if (field == null || !field.isEditable()) {
            return false;
        }
        Bundle values = new Bundle();
        values.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text);
        return field.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, values);
    }
}
