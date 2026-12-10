/* SPDX-License-Identifier: GPL-3.0-or-later */

#include <gst/app/gstappsink.h>
#include <gst/video/video.h>
#include <obs/obs-module.h>
#include <obs/util/platform.h>
#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include <unistd.h>

OBS_DECLARE_MODULE()

#define VIRTUAL_VIDEO "/sys/devices/virtual/video4linux"
#define PULL_TIMEOUT (100 * GST_MSECOND)
#define SIGNAL_TIMEOUT (3 * GST_SECOND)

#define HDR_LABEL "OpenCapture OBS HDR"
#define SDR_LABEL "Elgato 4K X (Bridge)"
#define HDR_RETRY (5 * GST_SECOND)

/* Labels in order of preference. The HDR feed carries P010 PQ that OBS tone
 * maps itself for an SDR canvas, which avoids the bridge's SDR conversion. */
struct bridge_kind {
	const char *name;
	const char *labels[2];
};

static const struct bridge_kind hdr_kind = {"OpenCapture HDR10", {HDR_LABEL, NULL}};
static const struct bridge_kind auto_kind = {"OpenCapture", {HDR_LABEL, SDR_LABEL}};

struct bridge_format {
	const char *fourcc;
	GstVideoFormat raw;
	enum video_format obs;
	bool jpeg;
};

static const struct bridge_format formats[] = {
	{"P010", GST_VIDEO_FORMAT_P010_10LE, VIDEO_FORMAT_P010, false},
	{"YU12", GST_VIDEO_FORMAT_I420, VIDEO_FORMAT_I420, false},
	{"NV12", GST_VIDEO_FORMAT_NV12, VIDEO_FORMAT_NV12, false},
	{"YUYV", GST_VIDEO_FORMAT_YUY2, VIDEO_FORMAT_YUY2, false},
	{"MJPG", GST_VIDEO_FORMAT_I420, VIDEO_FORMAT_I420, true},
};

struct bridge_source {
	obs_source_t *source;
	const struct bridge_kind *kind;
	GThread *worker;
	GMutex mutex;
	GCond wake;
	bool visible;
	bool closing;
	uint64_t hdr_retry_at;
};

static char *read_attribute(const char *node, const char *attribute)
{
	g_autofree char *path = g_build_filename(VIRTUAL_VIDEO, node, attribute, NULL);
	char *value = NULL;

	return g_file_get_contents(path, &value, NULL, NULL) ? g_strchomp(value) : NULL;
}

static char *active_mode(const char *node)
{
	g_autofree char *state = read_attribute(node, "state");
	if (g_strcmp0(state, "capture") != 0)
		return NULL;

	return read_attribute(node, "format");
}

static const struct bridge_format *bridge_format(const char *label, const char *mode)
{
	if (!mode || strlen(mode) < 6 || mode[4] != ':')
		return NULL;
	const bool hdr = g_strcmp0(label, HDR_LABEL) == 0;
	for (size_t i = 0; i < G_N_ELEMENTS(formats); i++) {
		const struct bridge_format *format = &formats[i];
		if (hdr == (format->obs == VIDEO_FORMAT_P010) && strncmp(mode, format->fourcc, 4) == 0)
			return format;
	}
	return NULL;
}

static char *find_labeled(const char *wanted, char **mode)
{
	/* Only virtual nodes with the packaged bridge's names are candidates. */
	g_autoptr(GDir) devices = g_dir_open(VIRTUAL_VIDEO, 0, NULL);
	if (!devices)
		return NULL;

	const char *node;
	while ((node = g_dir_read_name(devices))) {
		if (!g_str_has_prefix(node, "video") || node[5] == '\0' ||
		    strspn(node + 5, "0123456789") != strlen(node + 5))
			continue;
		g_autofree char *label = read_attribute(node, "name");
		if (g_strcmp0(label, wanted) != 0)
			continue;
		g_autofree char *current = active_mode(node);
		if (bridge_format(wanted, current)) {
			*mode = g_steal_pointer(&current);
			return g_strdup(node);
		}
	}
	return NULL;
}

static bool hdr_allowed(struct bridge_source *state)
{
	return os_gettime_ns() >= state->hdr_retry_at;
}

static char *find_bridge(struct bridge_source *state, const char **label, char **mode)
{
	for (size_t i = 0; i < G_N_ELEMENTS(state->kind->labels) && state->kind->labels[i]; i++) {
		const char *candidate = state->kind->labels[i];
		const bool fallback_exists = i + 1 < G_N_ELEMENTS(state->kind->labels) && state->kind->labels[i + 1];
		if (g_strcmp0(candidate, HDR_LABEL) == 0 && fallback_exists && !hdr_allowed(state))
			continue;
		char *node = find_labeled(candidate, mode);
		if (node) {
			*label = candidate;
			return node;
		}
	}
	return NULL;
}

static GstCaps *mode_caps(const char *mode, const struct bridge_format *format)
{
	g_auto(GStrv) fields = g_strsplit_set(mode + 5, "x@/", 0);
	const guint count = g_strv_length(fields);
	if (count < 3 || count > 4)
		return NULL;

	guint64 values[4] = {0, 0, 0, 1};
	for (guint i = 0; i < count; i++) {
		if (!g_ascii_string_to_unsigned(fields[i], 10, 1, G_MAXINT, &values[i], NULL))
			return NULL;
	}
	if (values[0] % 2 || (format->obs != VIDEO_FORMAT_YUY2 && values[1] % 2))
		return NULL;

	GstCaps *caps = gst_caps_new_simple(format->jpeg ? "image/jpeg" : "video/x-raw", "width", G_TYPE_INT,
					   (int)values[0], "height", G_TYPE_INT, (int)values[1], "framerate",
					   GST_TYPE_FRACTION, (int)values[2], (int)values[3], NULL);
	if (!format->jpeg)
		gst_caps_set_simple(caps, "format", G_TYPE_STRING, gst_video_format_to_string(format->raw),
				    "colorimetry", G_TYPE_STRING,
				    format->obs == VIDEO_FORMAT_P010 ? "bt2100-pq" : "bt709", "pixel-aspect-ratio",
				    GST_TYPE_FRACTION, 1, 1, NULL);
	return caps;
}

static bool visible(struct bridge_source *state)
{
	g_mutex_lock(&state->mutex);
	const bool active = state->visible && !state->closing;
	g_mutex_unlock(&state->mutex);
	return active;
}

static bool wait_for_visibility(struct bridge_source *state)
{
	g_mutex_lock(&state->mutex);
	while (!state->visible && !state->closing)
		g_cond_wait(&state->wake, &state->mutex);
	const bool open = !state->closing;
	g_mutex_unlock(&state->mutex);
	return open;
}

static uint64_t frame_time(GstElement *pipeline, GstSample *sample, GstBuffer *buffer)
{
	const uint64_t now = os_gettime_ns();
	const GstSegment *segment = gst_sample_get_segment(sample);
	if (!segment || segment->format != GST_FORMAT_TIME || !GST_BUFFER_PTS_IS_VALID(buffer))
		return now;

	const GstClockTime running = gst_segment_to_running_time(segment, GST_FORMAT_TIME, GST_BUFFER_PTS(buffer));
	const GstClockTime base = gst_element_get_base_time(pipeline);
	if (!GST_CLOCK_TIME_IS_VALID(running) || !GST_CLOCK_TIME_IS_VALID(base) || running >= GST_CLOCK_TIME_NONE - base)
		return now;

	const uint64_t timestamp = base + running;
	return timestamp <= now + GST_SECOND && (timestamp >= now || now - timestamp < SIGNAL_TIMEOUT) ? timestamp : now;
}

static bool output_frame(struct bridge_source *state, GstElement *pipeline, GstSample *sample,
			 const struct bridge_format *format, uint64_t *last_time)
{
	GstVideoInfo info;
	GstBuffer *buffer = gst_sample_get_buffer(sample);
	if (!buffer || !gst_video_info_from_caps(&info, gst_sample_get_caps(sample)) ||
	    GST_VIDEO_INFO_FORMAT(&info) != format->raw || GST_VIDEO_INFO_WIDTH(&info) % 2 ||
	    (format->obs != VIDEO_FORMAT_YUY2 && GST_VIDEO_INFO_HEIGHT(&info) % 2))
		return false;

	const bool hdr = format->obs == VIDEO_FORMAT_P010;
	const enum video_colorspace sdr_color =
		info.colorimetry.matrix == GST_VIDEO_COLOR_MATRIX_BT601 ? VIDEO_CS_601 : VIDEO_CS_709;
	const enum video_colorspace color = hdr ? VIDEO_CS_2100_PQ : sdr_color;
	const bool full_range = !hdr && info.colorimetry.range == GST_VIDEO_COLOR_RANGE_0_255;
	struct obs_source_frame2 frame = {
		.width = GST_VIDEO_INFO_WIDTH(&info),
		.height = GST_VIDEO_INFO_HEIGHT(&info),
		.timestamp = frame_time(pipeline, sample, buffer),
		.format = format->obs,
		.range = full_range ? VIDEO_RANGE_FULL : VIDEO_RANGE_PARTIAL,
		.trc = hdr ? VIDEO_TRC_PQ : VIDEO_TRC_DEFAULT,
	};
	if (!video_format_get_parameters_for_format(color, frame.range, frame.format, frame.color_matrix,
						   frame.color_range_min, frame.color_range_max))
		return false;

	GstVideoFrame mapped;
	if (!gst_video_frame_map(&mapped, &info, buffer, GST_MAP_READ))
		return false;

	bool valid = true;
	for (unsigned int plane = 0; plane < GST_VIDEO_INFO_N_PLANES(&info); plane++) {
		const int stride = GST_VIDEO_FRAME_PLANE_STRIDE(&mapped, plane);
		uint64_t row_bytes = frame.width;
		if (format->obs == VIDEO_FORMAT_P010 || format->obs == VIDEO_FORMAT_YUY2)
			row_bytes *= 2;
		else if (format->obs == VIDEO_FORMAT_I420 && plane != 0)
			row_bytes /= 2;
		frame.data[plane] = GST_VIDEO_FRAME_PLANE_DATA(&mapped, plane);
		if (stride <= 0 || (uint64_t)stride < row_bytes || !frame.data[plane]) {
			valid = false;
			break;
		}
		frame.linesize[plane] = (uint32_t)stride;
	}
	if (valid) {
		if (frame.timestamp <= *last_time)
			frame.timestamp = *last_time + 1;
		if (!*last_time)
			blog(LOG_INFO, "[%s] Capturing %ux%u %s", state->kind->name, frame.width, frame.height, format->fourcc);
		*last_time = frame.timestamp;
		/* libobs copies the planes before returning. */
		obs_source_output_video2(state->source, &frame);
	}
	gst_video_frame_unmap(&mapped);
	return valid;
}

/* The bridge's loopback devices are read-only for users so that only the
 * bridge output shows up in V4L2 device lists. v4l2src opens devices
 * read-write, so frames are read with read() through fdsrc instead. */
static int open_loopback(const char *device)
{
	int fd = open(device, O_RDONLY | O_CLOEXEC | O_NONBLOCK);
	if (fd < 0)
		return -1;
	/* v4l2loopback reports frames to poll() only after a first read. */
	char byte;
	if (read(fd, &byte, 1) < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
		close(fd);
		return -1;
	}
	const int flags = fcntl(fd, F_GETFL);
	if (flags < 0 || fcntl(fd, F_SETFL, flags & ~O_NONBLOCK) < 0) {
		close(fd);
		return -1;
	}
	return fd;
}

static gsize frame_size(GstCaps *caps, const struct bridge_format *format)
{
	const GstStructure *mode = gst_caps_get_structure(caps, 0);
	int width = 0, height = 0;
	if (!gst_structure_get_int(mode, "width", &width) || !gst_structure_get_int(mode, "height", &height))
		return 0;
	if (format->jpeg)
		return (gsize)width * (gsize)height * 2;
	GstVideoInfo info;
	return gst_video_info_from_caps(&info, caps) ? GST_VIDEO_INFO_SIZE(&info) : 0;
}

static bool preferred_available(struct bridge_source *state, const char *label)
{
	if (g_strcmp0(label, state->kind->labels[0]) == 0 || !hdr_allowed(state))
		return false;
	g_autofree char *mode = NULL;
	g_autofree char *node = find_labeled(state->kind->labels[0], &mode);
	return node != NULL;
}

static void capture(struct bridge_source *state, const char *node, const char *label, const char *mode)
{
	const struct bridge_format *format = bridge_format(label, mode);
	if (!format)
		return;
	g_autoptr(GstCaps) caps = mode_caps(mode, format);
	if (!caps)
		return;
	const gsize size = frame_size(caps, format);
	if (!size)
		return;

	g_autoptr(GError) error = NULL;
	g_autofree char *description = g_strconcat(
		"fdsrc name=input do-timestamp=true ! capsfilter name=mode",
		format->jpeg ? " ! jpegdec ! videoconvert ! video/x-raw,format=I420" : "",
		" ! appsink name=frames sync=false async=false max-buffers=1 drop=true enable-last-sample=false", NULL);
	g_autoptr(GstElement) pipeline = gst_parse_launch(description, &error);
	if (!pipeline || error) {
		blog(LOG_DEBUG, "[%s] Cannot create capture pipeline: %s", state->kind->name,
		     error ? error->message : "unknown error");
		return;
	}

	g_autoptr(GstElement) input = gst_bin_get_by_name(GST_BIN(pipeline), "input");
	g_autoptr(GstElement) filter = gst_bin_get_by_name(GST_BIN(pipeline), "mode");
	g_autoptr(GstElement) sink = gst_bin_get_by_name(GST_BIN(pipeline), "frames");
	g_autoptr(GstBus) bus = gst_element_get_bus(pipeline);
	g_autoptr(GstClock) clock = gst_system_clock_obtain();
	g_autofree char *device = g_build_filename("/dev", node, NULL);
	const int fd = open_loopback(device);
	if (fd < 0) {
		blog(LOG_DEBUG, "[%s] Cannot open %s: %s", state->kind->name, device, g_strerror(errno));
		return;
	}
	g_object_set(input, "fd", fd, "blocksize", (guint)size, NULL);
	g_object_set(filter, "caps", caps, NULL);
	gst_pipeline_use_clock(GST_PIPELINE(pipeline), clock);

	bool stalled = false;
	if (gst_element_set_state(pipeline, GST_STATE_PLAYING) != GST_STATE_CHANGE_FAILURE) {
		uint64_t last_time = 0;
		uint64_t last_frame = os_gettime_ns();
		uint64_t next_check = last_frame;
		while (visible(state)) {
			g_autoptr(GstSample) sample = gst_app_sink_try_pull_sample(GST_APP_SINK(sink), PULL_TIMEOUT);
			const uint64_t now = os_gettime_ns();
			if (now >= next_check) {
				g_autofree char *current = active_mode(node);
				if (g_strcmp0(current, mode) != 0 || preferred_available(state, label))
					break;
				next_check = now + 250 * GST_MSECOND;
			}
			g_autoptr(GstMessage) message = gst_bus_pop_filtered(bus, GST_MESSAGE_ERROR | GST_MESSAGE_EOS);
			if (message || now - last_frame >= SIGNAL_TIMEOUT) {
				stalled = !message;
				break;
			}
			if (sample && output_frame(state, pipeline, sample, format, &last_time))
				last_frame = now;
		}
		if (last_time && !preferred_available(state, label))
			obs_source_output_video2(state->source, NULL);
	}
	gst_element_set_state(pipeline, GST_STATE_NULL);
	close(fd);
	/* A stopped HDR feed can keep its last format for a while; use the SDR
	 * bridge output in the meantime. */
	if (stalled && g_strcmp0(label, HDR_LABEL) == 0)
		state->hdr_retry_at = os_gettime_ns() + HDR_RETRY;
}

static gpointer worker(gpointer data)
{
	struct bridge_source *state = data;
	while (wait_for_visibility(state)) {
		g_autofree char *mode = NULL;
		const char *label = NULL;
		g_autofree char *node = find_bridge(state, &label, &mode);
		if (node && visible(state))
			capture(state, node, label, mode);

		g_mutex_lock(&state->mutex);
		if (state->visible && !state->closing)
			g_cond_wait_until(&state->wake, &state->mutex, g_get_monotonic_time() + G_USEC_PER_SEC);
		g_mutex_unlock(&state->mutex);
	}
	return NULL;
}

static const char *hdr_name(void *unused)
{
	UNUSED_PARAMETER(unused);
	return hdr_kind.name;
}

static const char *auto_name(void *unused)
{
	UNUSED_PARAMETER(unused);
	return auto_kind.name;
}

static void *source_create(obs_source_t *source, const struct bridge_kind *kind)
{
	struct bridge_source *state = g_new0(struct bridge_source, 1);
	state->source = source;
	state->kind = kind;
	g_mutex_init(&state->mutex);
	g_cond_init(&state->wake);
	obs_source_set_async_unbuffered(source, true);
	state->worker = g_thread_new("opencapture-video", worker, state);
	return state;
}

static void *hdr_create(obs_data_t *settings, obs_source_t *source)
{
	UNUSED_PARAMETER(settings);
	return source_create(source, &hdr_kind);
}

static void *auto_create(obs_data_t *settings, obs_source_t *source)
{
	UNUSED_PARAMETER(settings);
	return source_create(source, &auto_kind);
}

static void source_destroy(void *data)
{
	struct bridge_source *state = data;
	g_mutex_lock(&state->mutex);
	state->closing = true;
	g_cond_signal(&state->wake);
	g_mutex_unlock(&state->mutex);
	g_thread_join(state->worker);
	g_cond_clear(&state->wake);
	g_mutex_clear(&state->mutex);
	g_free(state);
}

static void set_visible(struct bridge_source *state, bool shown)
{
	g_mutex_lock(&state->mutex);
	state->visible = shown;
	g_cond_signal(&state->wake);
	g_mutex_unlock(&state->mutex);
}

static void source_show(void *data)
{
	set_visible(data, true);
}

static void source_hide(void *data)
{
	set_visible(data, false);
}

bool obs_module_load(void)
{
	g_autoptr(GError) error = NULL;
	if (!gst_init_check(NULL, NULL, &error)) {
		blog(LOG_ERROR, "[OpenCapture] GStreamer initialization failed: %s",
		     error ? error->message : "unknown error");
		return false;
	}

	static struct obs_source_info hdr = {
		.id = "opencapture_hdr10",
		.type = OBS_SOURCE_TYPE_INPUT,
		/* Superseded by the automatic source; existing scenes keep working. */
		.output_flags = OBS_SOURCE_ASYNC_VIDEO | OBS_SOURCE_DO_NOT_DUPLICATE | OBS_SOURCE_CAP_DONT_SHOW_PROPERTIES |
				OBS_SOURCE_DEPRECATED,
		.get_name = hdr_name,
		.create = hdr_create,
		.destroy = source_destroy,
		.show = source_show,
		.hide = source_hide,
	};
	static struct obs_source_info sdr = {
		.id = "opencapture_sdr",
		.type = OBS_SOURCE_TYPE_INPUT,
		.output_flags = OBS_SOURCE_ASYNC_VIDEO | OBS_SOURCE_DO_NOT_DUPLICATE | OBS_SOURCE_CAP_DONT_SHOW_PROPERTIES,
		.get_name = auto_name,
		.create = auto_create,
		.destroy = source_destroy,
		.show = source_show,
		.hide = source_hide,
	};
	obs_register_source(&hdr);
	obs_register_source(&sdr);
	return true;
}

const char *obs_module_description(void)
{
	return "Low-latency SDR and HDR10 video from the OpenCapture bridge";
}
