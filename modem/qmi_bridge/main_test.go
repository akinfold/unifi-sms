package main

import (
	"bytes"
	"errors"
	"io"
	"net"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

type lockedBuffer struct {
	mu sync.Mutex
	bytes.Buffer
	onWrite func(string)
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.onWrite != nil {
		b.onWrite(string(p))
	}
	return b.Buffer.Write(p)
}

func (b *lockedBuffer) contents() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.Buffer.String()
}

type stageRecord struct {
	phase string
	count int
}

func parseDiagnostics(t *testing.T, text string) []stageRecord {
	t.Helper()
	pattern := regexp.MustCompile(`^QMI1 ([a-z_]+) ([0-9]+) ([0-9]+)$`)
	if !strings.HasSuffix(text, "\n") {
		t.Fatalf("diagnostics lack trailing newline: %q", text)
	}
	var records []stageRecord
	seen := make(map[string]bool)
	var previous uint64
	for _, line := range strings.Split(strings.TrimSuffix(text, "\n"), "\n") {
		match := pattern.FindStringSubmatch(line)
		if match == nil {
			t.Fatalf("invalid diagnostic: %q", line)
		}
		elapsed, err := strconv.ParseUint(match[2], 10, 64)
		if err != nil || elapsed < previous {
			t.Fatalf("invalid elapsed time: %q", line)
		}
		previous = elapsed
		count, err := strconv.Atoi(match[3])
		if err != nil || seen[match[1]] {
			t.Fatalf("invalid count or repeated stage: %q", line)
		}
		seen[match[1]] = true
		records = append(records, stageRecord{match[1], count})
	}
	return records
}

func requireRecords(t *testing.T, text string, expected []stageRecord) {
	t.Helper()
	actual := parseDiagnostics(t, text)
	if len(actual) != len(expected) {
		t.Fatalf("stages = %v, want %v", actual, expected)
	}
	for index := range expected {
		if actual[index] != expected[index] {
			t.Fatalf("stages = %v, want %v", actual, expected)
		}
	}
}

func TestBridgeConnectFailure(t *testing.T) {
	var diagnostics lockedBuffer
	dial := func(network, address string, timeout time.Duration) (net.Conn, error) {
		if network != "unix" || address != "@qmi-proxy" || timeout != 5*time.Second {
			t.Errorf("unexpected dial arguments: %q %q %v", network, address, timeout)
		}
		return nil, errors.New("private connection detail")
	}
	var output bytes.Buffer
	code := runBridge(io.NopCloser(strings.NewReader("")), &output, &diagnostics, dial)
	if code != 1 || output.Len() != 0 {
		t.Fatalf("failed dial returned %d and wrote %d bytes", code, output.Len())
	}
	requireRecords(t, diagnostics.contents(), []stageRecord{{"start", 0}, {"connect_failed", 0}})
}

func TestBridgeTransparentExchange(t *testing.T) {
	input, sender := io.Pipe()
	defer sender.Close()
	client, server := net.Pipe()
	defer server.Close()
	request := []byte{0, 1, 255, 13, 10, 0}
	response := []byte{255, 0, 2, 10, 13}
	forwarded := make(chan struct{})
	var output, diagnostics lockedBuffer
	ready := make(chan struct{})
	output.onWrite = func(chunk string) {
		if chunk == "QMI1 READY\n" {
			close(ready)
		}
	}
	diagnostics.onWrite = func(line string) {
		if strings.HasPrefix(line, "QMI1 request_forwarded ") {
			close(forwarded)
		}
	}
	serverDone := make(chan error, 1)
	go func() {
		defer server.Close()
		got := make([]byte, len(request))
		_, err := io.ReadFull(server, got)
		if err == nil && !bytes.Equal(got, request) {
			err = errors.New("request changed")
		}
		if err == nil {
			<-forwarded
			_, err = server.Write(response)
		}
		serverDone <- err
	}()
	senderDone := make(chan error, 1)
	go func() {
		select {
		case <-ready:
		case <-time.After(5 * time.Second):
			sender.Close()
			senderDone <- errors.New("bridge did not signal readiness")
			return
		}
		_, err := sender.Write(request)
		senderDone <- err
	}()
	code := runBridge(input, &output, &diagnostics, func(string, string, time.Duration) (net.Conn, error) { return client, nil })
	if err := <-serverDone; err != nil {
		t.Fatal(err)
	}
	if err := <-senderDone; err != nil {
		t.Fatal(err)
	}
	if code != 0 || output.contents() != "QMI1 READY\n"+string(response) {
		t.Fatalf("exit code = %d, output = %q", code, output.contents())
	}
	records := parseDiagnostics(t, diagnostics.contents())
	if len(records) != 5 || records[0] != (stageRecord{"start", 0}) || records[1] != (stageRecord{"connected", 0}) {
		t.Fatalf("unexpected stages: %v", records)
	}
	counts := make(map[string]int)
	for _, record := range records[2:] {
		counts[record.phase] = record.count
	}
	if counts["request_received"] != len(request) || counts["request_forwarded"] != len(request) || counts["response_received"] != len(response) {
		t.Fatalf("unexpected first chunk counts: %v", counts)
	}
}

type errorReader struct{}

func (errorReader) Read([]byte) (int, error) { return 0, errors.New("private read detail") }

type errorWriter struct{}

func (errorWriter) Write([]byte) (int, error) { return 0, errors.New("private write detail") }

type stubConn struct {
	reader   io.Reader
	writer   io.Writer
	closed   chan struct{}
	once     sync.Once
	deadline time.Time
}

func (c *stubConn) Read(p []byte) (int, error) {
	if c.reader != nil {
		return c.reader.Read(p)
	}
	<-c.closed
	return 0, net.ErrClosed
}
func (c *stubConn) Write(p []byte) (int, error) {
	if c.writer != nil {
		return c.writer.Write(p)
	}
	return len(p), nil
}
func (c *stubConn) Close() error {
	c.once.Do(func() { close(c.closed) })
	return nil
}
func (c *stubConn) LocalAddr() net.Addr               { return nil }
func (c *stubConn) RemoteAddr() net.Addr              { return nil }
func (c *stubConn) SetDeadline(value time.Time) error { c.deadline = value; return nil }
func (c *stubConn) SetReadDeadline(time.Time) error   { return nil }
func (c *stubConn) SetWriteDeadline(time.Time) error  { return nil }

func TestBridgeStreamFailures(t *testing.T) {
	failAfterReady := checkWriter{write: func(p []byte) (int, error) {
		if string(p) == readyMarker {
			return len(p), nil
		}
		return 0, errors.New("response write failed")
	}}
	cases := []struct {
		name     string
		input    io.Reader
		proxy    io.Reader
		writer   io.Writer
		output   io.Writer
		expected []stageRecord
	}{
		{"stdin", errorReader{}, nil, nil, io.Discard, []stageRecord{{"stdin_failed", 0}}},
		{"proxy_write", strings.NewReader("request"), nil, errorWriter{}, io.Discard, []stageRecord{{"request_received", 7}, {"proxy_write_failed", 0}}},
		{"proxy_read", nil, errorReader{}, nil, io.Discard, []stageRecord{{"proxy_read_failed", 0}}},
		{"ready", nil, nil, nil, errorWriter{}, []stageRecord{{"stdout_failed", 0}}},
		{"short_ready", nil, nil, nil, shortWriter{}, []stageRecord{{"stdout_failed", 0}}},
		{"stdout", nil, strings.NewReader("response"), nil, failAfterReady, []stageRecord{{"response_received", 8}, {"stdout_failed", 0}}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			input, sender := io.Pipe()
			defer sender.Close()
			var source io.ReadCloser = input
			if tc.input != nil {
				source = io.NopCloser(tc.input)
				defer input.Close()
			}
			conn := &stubConn{reader: tc.proxy, writer: tc.writer, closed: make(chan struct{})}
			var diagnostics lockedBuffer
			before := time.Now()
			code := runBridge(source, tc.output, &diagnostics, func(string, string, time.Duration) (net.Conn, error) { return conn, nil })
			if code != 1 {
				t.Fatalf("exit code = %d, want 1", code)
			}
			select {
			case <-conn.closed:
			default:
				t.Fatal("proxy remains open after stream failure")
			}
			if conn.deadline.Before(before.Add(2*time.Minute)) || conn.deadline.After(time.Now().Add(2*time.Minute)) {
				t.Fatalf("unexpected proxy deadline: %v", conn.deadline)
			}
			expected := append([]stageRecord{{"start", 0}, {"connected", 0}}, tc.expected...)
			requireRecords(t, diagnostics.contents(), expected)
		})
	}
}

func TestBridgeEitherEOF(t *testing.T) {
	for _, stdinEOF := range []bool{false, true} {
		t.Run(strconv.FormatBool(stdinEOF), func(t *testing.T) {
			input, sender := io.Pipe()
			defer sender.Close()
			conn := &stubConn{closed: make(chan struct{})}
			var source io.ReadCloser = input
			if stdinEOF {
				source = io.NopCloser(strings.NewReader(""))
				defer input.Close()
			} else {
				conn.reader = strings.NewReader("")
			}
			var diagnostics lockedBuffer
			if code := runBridge(source, io.Discard, &diagnostics, func(string, string, time.Duration) (net.Conn, error) { return conn, nil }); code != 0 {
				t.Fatalf("exit code = %d, want 0", code)
			}
			requireRecords(t, diagnostics.contents(), []stageRecord{{"start", 0}, {"connected", 0}})
			select {
			case <-conn.closed:
			default:
				t.Fatal("proxy remains open after EOF")
			}
		})
	}
}

func TestCopyDiagnosticsRemainBounded(t *testing.T) {
	payload := bytes.Repeat([]byte{0, 255, 10}, 40000)
	var output, diagnostics bytes.Buffer
	d := &bridgeDiagnostics{started: time.Now(), output: &diagnostics, seen: make(map[string]bool)}
	result := relayCopy(&output, bytes.NewReader(payload), d, "request_received", "request_forwarded", "stdin_failed", "proxy_write_failed")
	if result.err != nil || !bytes.Equal(output.Bytes(), payload) {
		t.Fatalf("relay changed payload or failed: %v", result.err)
	}
	requireRecords(t, diagnostics.String(), []stageRecord{{"request_received", 32768}, {"request_forwarded", 32768}})
}

type shortWriter struct{}

func (shortWriter) Write(p []byte) (int, error) { return len(p) - 1, nil }

func TestCopyRejectsShortWrite(t *testing.T) {
	var diagnostics bytes.Buffer
	d := &bridgeDiagnostics{started: time.Now(), output: &diagnostics, seen: make(map[string]bool)}
	result := relayCopy(shortWriter{}, strings.NewReader("request"), d, "request_received", "request_forwarded", "stdin_failed", "proxy_write_failed")
	if result.err != io.ErrShortWrite || result.phase != "proxy_write_failed" {
		t.Fatalf("result = %v, want proxy short write", result)
	}
	requireRecords(t, diagnostics.String(), []stageRecord{{"request_received", 7}})
}

func TestResponseDiagnosticPrecedesStdout(t *testing.T) {
	var diagnostics bytes.Buffer
	d := &bridgeDiagnostics{started: time.Now(), output: &diagnostics, seen: make(map[string]bool)}
	writer := checkWriter{write: func(p []byte) (int, error) {
		requireRecords(t, diagnostics.String(), []stageRecord{{"response_received", len(p)}})
		return len(p), nil
	}}
	result := relayCopy(writer, strings.NewReader("response"), d, "response_received", "", "proxy_read_failed", "stdout_failed")
	if result.err != nil {
		t.Fatal(result.err)
	}
}

type checkWriter struct{ write func([]byte) (int, error) }

func (w checkWriter) Write(p []byte) (int, error) { return w.write(p) }
