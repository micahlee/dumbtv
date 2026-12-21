package tv.dumbtv.home;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.TreeMap;

/** Weather meanings and chart coordinates, independent of Android drawing. */
final class ReviewWeather {
    enum Kind { CLEAR, PARTLY_CLOUDY, CLOUDY, RAIN, STORM, SNOW, ICE, MIX, FOG, WIND, UNKNOWN }
    private ReviewWeather() {}

    static Kind kind(String condition) {
        String value = condition.toLowerCase(Locale.ROOT);
        if (value.contains("thunder")) return Kind.STORM;
        boolean snow = value.contains("snow") || value.contains("flurr");
        boolean rain = value.contains("rain") || value.contains("drizz");
        if (value.contains("wintry") || (snow && (rain || value.contains("sleet")))) return Kind.MIX;
        if (value.contains("sleet") || value.contains("ice pellet") || value.contains("hail")
                || value.contains("freezing rain") || value.contains("freezing drizz")) return Kind.ICE;
        if (snow) return Kind.SNOW;
        if (rain || value.contains("shower")) return Kind.RAIN;
        if (value.contains("fog") || value.contains("mist") || value.contains("haze") || value.contains("smoke")) return Kind.FOG;
        if (value.contains("partly") || value.contains("mostly sunny") || value.contains("few clouds")) return Kind.PARTLY_CLOUDY;
        if (value.contains("cloud") || value.contains("overcast")) return Kind.CLOUDY;
        if (value.contains("windy") || value.contains("breezy") || value.contains("gusty")) return Kind.WIND;
        if (value.contains("sunny") || value.contains("clear")) return Kind.CLEAR;
        return Kind.UNKNOWN;
    }

    static boolean stale(long now, long fetched, long issued, long validUntil, boolean error) {
        return error || fetched <= 0 || fetched > now + 60000 || now-fetched > 7200000
                || (validUntil > 0 ? now >= validUntil : issued <= 0 || now-issued > 21600000);
    }

    static boolean affectsDay(long now, long start, long end, long effective, long expires) {
        return effective > 0 && effective < end && expires > Math.max(Math.max(now, start), effective);
    }

    static boolean impactOn(String date, String marked, long now, long until) {
        return date.equals(marked) && until > now;
    }

    static boolean alertCurrent(long now, long checked, boolean error) {
        return !error && checked > 0 && checked <= now + 60000 && now-checked < 900000;
    }

    static final class Hour {
        final long start, end;
        final double temperature, minimum, maximum;
        final int sources;
        final Double rain;
        final String condition;
        final boolean day;
        Hour(long start, long end, double temperature, Double rain, String condition, boolean day) {
            this(start, end, temperature, rain, condition, day, 0, temperature, temperature);
        }
        Hour(long start, long end, double temperature, Double rain, String condition, boolean day,
             int sources, double minimum, double maximum) {
            this.sources = sources >= 1 && sources <= 3 && minimum >= -150 && maximum <= 150
                    && minimum <= temperature && temperature <= maximum ? sources : 0;
            this.minimum = this.sources > 1 ? minimum : temperature;
            this.maximum = this.sources > 1 ? maximum : temperature;
            this.start = start; this.end = end; this.temperature = temperature;
            this.rain = rain != null && Double.isFinite(rain) && rain >= 0 && rain <= 100 ? rain : null;
            this.condition = condition; this.day = day;
        }
        String guidance() {
            if (sources == 0) return "NWS";
            if (sources == 1) return "1 source";
            return Math.round(minimum) + "–" + Math.round(maximum) + "° · " + sources + " sources";
        }
    }

    static final class Series {
        final List<Hour> hours;
        final double low, high;
        Series(List<Hour> input, long dayStart, long dayEnd, long now) {
            TreeMap<Long, Hour> ordered = new TreeMap<>();
            for (Hour hour : input) if (hour.end > hour.start && hour.end > now && hour.end > dayStart
                    && hour.start < dayEnd && Double.isFinite(hour.temperature)
                    && hour.temperature >= -150 && hour.temperature <= 150 && !ordered.containsKey(hour.start))
                ordered.put(hour.start, hour);
            hours = Collections.unmodifiableList(new ArrayList<>(ordered.values()));
            double min = Double.POSITIVE_INFINITY, max = Double.NEGATIVE_INFINITY;
            for (Hour hour : hours) { min = Math.min(min, hour.minimum); max = Math.max(max, hour.maximum); }
            if (hours.isEmpty()) { low = 0; high = 10; }
            else if (max-min < 1) { low = min-5; high = max+5; }
            else { low = Math.floor((min-2)/5)*5; high = Math.ceil((max+2)/5)*5; }
        }
        double x(int index) {
            if (hours.size() < 2) return .5;
            return (double)(hours.get(index).start-hours.get(0).start)
                    / (hours.get(hours.size()-1).start-hours.get(0).start);
        }
        double y(int index) { return (hours.get(index).temperature-low)/(high-low); }
        boolean connected(int index) { return index > 0 && hours.get(index-1).end == hours.get(index).start; }
    }
}
