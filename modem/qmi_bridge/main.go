// Relay one SSH session to the existing libqmi proxy on the modem host.
package main

import (
	"fmt"
	"io"
	"net"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"
)

const readyMarker = "QMI1 READY\n"

type bridgeDiagnostics struct {
	mu      sync.Mutex
	started time.Time
	output  io.Writer
	seen    map[string]bool
}

func (d *bridgeDiagnostics) emit(phase string, count int) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.seen[phase] {
		return
	}
	d.seen[phase] = true
	elapsed := time.Since(d.started).Microseconds()
	if elapsed < 0 {
		elapsed = 0
	}
	fmt.Fprintf(d.output, "QMI1 %s %d %d\n", phase, elapsed, count)
}

type copyResult struct {
	phase string
	err   error
}

func relayCopy(dst io.Writer, src io.Reader, d *bridgeDiagnostics, readPhase, writePhase, readFailure, writeFailure string) copyResult {
	buffer := make([]byte, 32*1024)
	firstRead, firstWrite := true, true
	for {
		n, readErr := src.Read(buffer)
		if n > 0 {
			if firstRead {
				firstRead = false
				d.emit(readPhase, n)
			}
			written, writeErr := dst.Write(buffer[:n])
			if writeErr == nil && written != n {
				writeErr = io.ErrShortWrite
			}
			if writeErr != nil {
				return copyResult{writeFailure, writeErr}
			}
			if firstWrite && writePhase != "" {
				firstWrite = false
				d.emit(writePhase, written)
			}
		}
		if readErr != nil {
			if readErr == io.EOF {
				return copyResult{}
			}
			return copyResult{readFailure, readErr}
		}
	}
}

func runBridge(input io.ReadCloser, output io.Writer, stderr io.Writer, dial func(string, string, time.Duration) (net.Conn, error)) int {
	d := &bridgeDiagnostics{started: time.Now(), output: stderr, seen: make(map[string]bool)}
	d.emit("start", 0)
	conn, err := dial("unix", "@qmi-proxy", 5*time.Second)
	if err != nil {
		d.emit("connect_failed", 0)
		return 1
	}
	defer input.Close()
	defer conn.Close()
	d.emit("connected", 0)
	conn.SetDeadline(time.Now().Add(2 * time.Minute))

	// The upload and the first QMI frame share stdin. Acknowledge startup
	// before either relay can read a request or write a proxy response.
	if n, err := output.Write([]byte(readyMarker)); err != nil || n != len(readyMarker) {
		d.emit("stdout_failed", 0)
		return 1
	}

	results := make(chan copyResult, 2)
	go func() {
		results <- relayCopy(conn, input, d, "request_received", "request_forwarded", "stdin_failed", "proxy_write_failed")
	}()
	go func() {
		results <- relayCopy(output, conn, d, "response_received", "", "proxy_read_failed", "stdout_failed")
	}()

	result := <-results
	if result.err != nil {
		d.emit(result.phase, 0)
		return 1
	}
	// Main exits without waiting on a device read that Close cannot interrupt.
	return 0
}

func main() {
	// Report a closed stdout pipe instead of exiting before Write returns.
	signal.Ignore(syscall.SIGPIPE)
	os.Exit(runBridge(os.Stdin, os.Stdout, os.Stderr, net.DialTimeout))
}
