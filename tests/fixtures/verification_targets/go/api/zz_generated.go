package fsm

import "errors"

type State int

const (
	Stopped State = iota
	Starting
	Running
	Stopping
)

type Machine struct {
	state State
}

func (m *Machine) Fire(ev string) error {
	switch m.state {
	case Stopped:
		if ev == "start" {
			m.state = Starting
		}
	case Starting:
		m.state = Running
	case Running:
		if ev == "stop" {
			m.state = Stopping
		}
	default:
		return errors.New("bad event")
	}
	return nil
}
