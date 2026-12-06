// Command gotrace2rvd converts a Go execution trace into rvdebugger's native
// JSON, which `python examples/replay_trace.py` replays in 3D.
//
// Record a trace with runtime/trace (trace.Start / trace.Stop) or
// `go test -trace trace.out`, then:
//
//	cd tools/gotrace2rvd
//	go mod tidy
//	go run . -o trace.rvd.json /path/to/trace.out
//
// Reads traces from Go 1.22+ (the tracev2 format of golang.org/x/exp/trace).
// The code itself needs Go 1.23+ (range-over-func); `go mod tidy` may raise
// the go directive to what the current golang.org/x/exp requires, which the
// default GOTOOLCHAIN=auto fetches.
//
// Mapping (one plane, group "go"; one lane per goroutine, "G<id> <func>"):
//   - running intervals become spans, named after the innermost user frame
//     where the goroutine stopped;
//   - blocked intervals become "blocked: <reason>" spans ("sync",
//     "chan receive", "select", ...) with the blocking call site in vars;
//   - the goroutine that unblocked another, and the one that created it, are
//     recorded as links (drawn as arrows between goroutine lanes);
//   - user regions (trace.WithRegion / StartRegion) become nested spans;
//   - user logs (trace.Log) become instants; a log whose category is LOCK,
//     RELEASE or BLOCKED and whose message is a mutex name becomes a lock
//     operation, e.g. trace.Log(ctx, "LOCK", "accounts").
//
// Go traces do not say which mutex a goroutine waits on, so lock pins and
// deadlock detection need the LOCK/RELEASE/BLOCKED logs.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"sort"
	"strings"

	"golang.org/x/exp/trace"
)

type rvEvent struct {
	Lane  string         `json:"lane"`
	Name  string         `json:"name"`
	TS    float64        `json:"ts"`
	Dur   float64        `json:"dur,omitempty"`
	Kind  string         `json:"kind,omitempty"`
	Group string         `json:"group"`
	Lock  string         `json:"lock,omitempty"`
	Vars  map[string]any `json:"vars,omitempty"`
	ID    string         `json:"id,omitempty"`
	Links []string       `json:"links,omitempty"`

	gid trace.GoID // lane is resolved at the end, once goroutine names are known
}

type region struct {
	name  string
	start trace.Time
}

type goroutine struct {
	name string // start function, if known

	running  bool
	runStart trace.Time
	runID    string
	runs     int
	runLinks []string // causes of the current run (creator)
	nextRun  []string // causes for the next run

	blocked    bool
	blockStart trace.Time
	reason     string
	blockAt    string

	inSyscall    bool
	syscallStart trace.Time

	regions []region
}

var lockCategories = map[string]string{
	"LOCK": "lock_acquire", "RELEASE": "lock_release", "BLOCKED": "lock_blocked",
}

func main() {
	out := flag.String("o", "", "output file (default: stdout)")
	flag.Usage = func() {
		fmt.Fprintf(flag.CommandLine.Output(), "usage: gotrace2rvd [-o out.json] trace.out\n")
		flag.PrintDefaults()
	}
	flag.Parse()
	if flag.NArg() != 1 {
		flag.Usage()
		os.Exit(2)
	}
	in, err := os.Open(flag.Arg(0))
	if err != nil {
		fatal(err)
	}
	defer in.Close()

	events, err := convert(in)
	if err != nil {
		fatal(err)
	}

	w := os.Stdout
	if *out != "" {
		if w, err = os.Create(*out); err != nil {
			fatal(err)
		}
		defer w.Close()
	}
	enc := json.NewEncoder(w)
	enc.SetIndent("", " ")
	doc := map[string]any{
		"rvdebugger": map[string]any{"version": 1, "source": "go runtime/trace"},
		"events":     events,
	}
	if err := enc.Encode(doc); err != nil {
		fatal(err)
	}
}

func fatal(err error) {
	fmt.Fprintln(os.Stderr, "gotrace2rvd:", err)
	os.Exit(1)
}

func convert(in io.Reader) ([]rvEvent, error) {
	r, err := trace.NewReader(in)
	if err != nil {
		return nil, err
	}
	gs := map[trace.GoID]*goroutine{}
	get := func(id trace.GoID) *goroutine {
		g, ok := gs[id]
		if !ok {
			g = &goroutine{}
			gs[id] = g
		}
		return g
	}
	var (
		events  []rvEvent
		t0, now trace.Time
		started bool
	)
	sec := func(t trace.Time) float64 { return float64(t-t0) / 1e9 }
	emit := func(gid trace.GoID, name string, start, end trace.Time, vars map[string]any,
		id string, links []string) {
		events = append(events, rvEvent{Name: name, TS: sec(start), Dur: float64(end-start) / 1e9,
			Group: "go", Vars: vars, ID: id, Links: links, gid: gid})
	}
	endRun := func(gid trace.GoID, g *goroutine, at trace.Time, stack trace.Stack) {
		if !g.running {
			return
		}
		name := innermostUserFrame(stack)
		if name == "" {
			name = "running"
		}
		emit(gid, name, g.runStart, at, nil, g.runID, g.runLinks)
		g.running, g.runLinks = false, nil
	}

	for {
		ev, err := r.ReadEvent()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		now = ev.Time()
		if !started {
			t0, started = now, true
		}

		switch ev.Kind() {
		case trace.EventStateTransition:
			st := ev.StateTransition()
			if st.Resource.Kind != trace.ResourceGoroutine {
				continue
			}
			gid := st.Resource.Goroutine()
			g := get(gid)
			from, to := st.Goroutine()
			actor := ev.Goroutine() // the goroutine running when this happened
			if g.name == "" {
				g.name = rootUserFrame(st.Stack)
			}

			// Creation: link the new goroutine's first run to its creator.
			if from == trace.GoNotExist && actor != trace.NoGoroutine && actor != gid {
				if c := gs[actor]; c != nil && c.running {
					g.nextRun = append(g.nextRun, c.runID)
				}
			}
			if from == trace.GoRunning && to != trace.GoRunning {
				endRun(gid, g, now, st.Stack)
			}
			if from == trace.GoWaiting && to != trace.GoWaiting && g.blocked {
				var links []string
				if actor != trace.NoGoroutine && actor != gid {
					if w := gs[actor]; w != nil && w.running {
						links = []string{w.runID} // who woke us
					}
				}
				vars := map[string]any{"reason": g.reason}
				if g.blockAt != "" {
					vars["at"] = g.blockAt
				}
				emit(gid, "blocked: "+g.reason, g.blockStart, now, vars, "", links)
				g.blocked = false
			}
			if from == trace.GoSyscall && to != trace.GoSyscall && g.inSyscall {
				emit(gid, "syscall", g.syscallStart, now, nil, "", nil)
				g.inSyscall = false
			}

			switch to {
			case trace.GoRunning:
				g.runs++
				g.running, g.runStart = true, now
				g.runID = fmt.Sprintf("g%d.r%d", gid, g.runs)
				g.runLinks, g.nextRun = g.nextRun, nil
			case trace.GoWaiting:
				reason := st.Reason
				if reason == "" {
					reason = "unknown"
				}
				g.blocked, g.blockStart = true, now
				g.reason, g.blockAt = reason, innermostUserFrame(st.Stack)
			case trace.GoSyscall:
				g.inSyscall, g.syscallStart = true, now
			}

		case trace.EventRegionBegin:
			if ev.Goroutine() == trace.NoGoroutine {
				continue
			}
			g := get(ev.Goroutine())
			g.regions = append(g.regions, region{ev.Region().Type, now})

		case trace.EventRegionEnd:
			gid := ev.Goroutine()
			if gid == trace.NoGoroutine {
				continue
			}
			g := get(gid)
			if n := len(g.regions); n > 0 {
				reg := g.regions[n-1]
				g.regions = g.regions[:n-1]
				emit(gid, reg.name, reg.start, now, nil, "", nil)
			}

		case trace.EventLog:
			gid := ev.Goroutine()
			if gid == trace.NoGoroutine {
				continue
			}
			get(gid)
			l := ev.Log()
			e := rvEvent{TS: sec(now), Group: "go", gid: gid, Kind: "instant"}
			if kind, ok := lockCategories[l.Category]; ok && l.Message != "" {
				e.Name, e.Kind, e.Lock = l.Category+" "+l.Message, kind, l.Message
			} else {
				e.Name = l.Category
				if e.Name == "" {
					e.Name = "log"
				}
				e.Vars = map[string]any{e.Name: l.Message}
			}
			events = append(events, e)
		}
	}

	// Close whatever is still open when the trace ends.
	for gid, g := range gs {
		endRun(gid, g, now, trace.NoStack)
		if g.blocked {
			emit(gid, "blocked: "+g.reason, g.blockStart, now,
				map[string]any{"reason": g.reason, "at": g.blockAt, "unfinished": true}, "", nil)
		}
		for i := len(g.regions) - 1; i >= 0; i-- {
			emit(gid, g.regions[i].name, g.regions[i].start, now, nil, "", nil)
		}
	}

	for i := range events {
		g := gs[events[i].gid]
		lane := fmt.Sprintf("G%d", events[i].gid)
		if g != nil && g.name != "" {
			lane += " " + g.name
		}
		events[i].Lane = lane
	}
	// Deterministic output: the closing loop above iterates a map.
	sort.SliceStable(events, func(i, j int) bool {
		if events[i].TS != events[j].TS {
			return events[i].TS < events[j].TS
		}
		return events[i].Lane < events[j].Lane
	})
	return events, nil
}

func isRuntime(fn string) bool {
	return fn == "" || strings.HasPrefix(fn, "runtime.") || strings.HasPrefix(fn, "runtime/") ||
		strings.HasPrefix(fn, "sync.") || strings.HasPrefix(fn, "internal/")
}

// innermostUserFrame is the first non-runtime function on the stack (stacks
// are innermost first): where user code blocked or stopped.
func innermostUserFrame(s trace.Stack) string {
	for f := range s.Frames() {
		if !isRuntime(f.Func) {
			return f.Func
		}
	}
	return ""
}

// rootUserFrame is the outermost non-runtime function: the goroutine's entry.
func rootUserFrame(s trace.Stack) string {
	root := ""
	for f := range s.Frames() {
		if !isRuntime(f.Func) {
			root = f.Func
		}
	}
	return root
}
