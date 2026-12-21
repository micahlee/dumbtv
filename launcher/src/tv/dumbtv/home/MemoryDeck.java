package tv.dumbtv.home;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

/** Shared by the review, preview and dream. All disk work runs on the photo worker. */
final class MemoryDeck {
    private static final int LIMIT = 1000; // also the maximum index size
    private final Set<String> played = new HashSet<>();
    private final Set<String> skipped = new HashSet<>();
    private final List<String> history = new ArrayList<>();
    private String last, day;
    private File journal;
    private boolean newRound = true;

    void open(File file, String date) {
        if (date.equals(day) && file.equals(journal)) return;
        journal = file;
        day = date;
        reset();
        if (!file.isFile() || file.length() > 128 * 1024) return;
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(
                new FileInputStream(file), StandardCharsets.UTF_8))) {
            if (!date.equals(reader.readLine())) return;
            String line;
            while ((line = reader.readLine()) != null) {
                String[] parts = line.split("\\t", -1);
                if (history.size() >= LIMIT || parts.length != 3 || !parts[0].matches("[0-9]{1,16}")
                        || !parts[1].matches("[01]") || MemoryDates.parse(parts[2]) == null) {
                    reset();
                    return;
                }
                if ("1".equals(parts[1])) played.clear();
                last = parts[2];
                played.add(last);
                history.add(line);
                newRound = false;
            }
        } catch (IOException ignored) { reset(); }
    }

    private void reset() {
        history.clear();
        played.clear();
        skipped.clear();
        last = null;
        newRound = true;
    }

    List<MemoryDates.Photo> order(List<MemoryDates.Photo> photos) {
        List<MemoryDates.Photo> result = new ArrayList<>();
        for (MemoryDates.Photo p : photos) {
            if (!played.contains(p.file) && !skipped.contains(p.file)) result.add(p);
        }
        if (result.isEmpty() && !photos.isEmpty()) {
            result.addAll(photos);
            newRound = true;
            skipped.clear();
        }
        Collections.shuffle(result);
        if (result.size() > 1 && result.get(0).file.equals(last)) Collections.swap(result, 0, 1);
        return result;
    }

    void shown(String file, long millis) {
        if (newRound) played.clear();
        played.add(file);
        last = file;
        history.add(millis + "\t" + (newRound ? "1" : "0") + "\t" + file);
        newRound = false;
        if (history.size() > LIMIT) history.remove(0);
        if (journal == null) return;
        File temp = new File(journal.getPath() + ".next");
        try {
            StringBuilder data = new StringBuilder(day).append('\n');
            for (String row : history) data.append(row).append('\n');
            try (FileOutputStream out = new FileOutputStream(temp)) {
                out.write(data.toString().getBytes(StandardCharsets.UTF_8));
                out.getFD().sync();
            }
            if (!temp.renameTo(journal)) temp.delete();
        } catch (IOException ignored) {
            // A storage failure must not stop playback or replace the last good history.
            temp.delete();
        }
    }

    void skip(String file) { skipped.add(file); }
}
