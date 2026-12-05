package improvementanalysis

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
)

// Advisor is the optional LLM assist. It is asked about a single pair of
// improvements and answers whether they ask for the same change. Text
// similarity decides everything on its own when no Advisor is configured.
type Advisor interface {
	Related(ctx context.Context, a, b Improvement) (bool, error)
}

// ErrNoCompletion is returned by PromptAdvisor when it was built without a
// completion function.
var ErrNoCompletion = errors.New("improvementanalysis: PromptAdvisor has no Complete function")

// CompleteFunc is the injected model call: prompt in, raw answer out. Keeping
// it a function means this package never depends on an HTTP client, a provider
// SDK or a settings object, and tests can stub the whole model with a closure.
type CompleteFunc func(ctx context.Context, prompt string) (string, error)

// PromptAdvisor asks a language model to judge borderline pairs.
//
// The advisor is only consulted for scores inside the advisory band below the
// related threshold (see Options.AdvisoryBand), so a slow or unreachable model
// can only affect the pairs text alone could not place, and AnalyzeImprovements
// records a warning and keeps going when the call fails.
type PromptAdvisor struct {
	Complete CompleteFunc
}

// Related asks the model about one pair and parses its answer.
func (a PromptAdvisor) Related(ctx context.Context, x, y Improvement) (bool, error) {
	if a.Complete == nil {
		return false, ErrNoCompletion
	}
	if err := ctx.Err(); err != nil {
		return false, err
	}
	raw, err := a.Complete(ctx, AdvisorPrompt(x, y))
	if err != nil {
		return false, err
	}
	related, ok := parseAdvisorDecision(raw)
	if !ok {
		return false, fmt.Errorf("improvementanalysis: unreadable advisor answer %q", strings.TrimSpace(raw))
	}
	return related, nil
}

// AdvisorPrompt renders the pair as a one-shot classification request. The
// expected answer is a JSON object, with a bare yes/no accepted as a fallback
// for models that ignore the format.
func AdvisorPrompt(a, b Improvement) string {
	var builder strings.Builder
	builder.WriteString("You compact a queue of software improvement proposals. ")
	builder.WriteString("Answer whether the two proposals below ask for the same change, ")
	builder.WriteString("so one of them can be dropped or both merged.\n")
	builder.WriteString("Reply with exactly one JSON object: {\"related\": true} or {\"related\": false}.\n\n")
	fmt.Fprintf(&builder, "Proposal A (target %s, kind %s):\n%s\n\n", a.Target, a.Kind, a.Title)
	if detail := strings.TrimSpace(a.Detail); detail != "" {
		fmt.Fprintf(&builder, "%s\n\n", detail)
	}
	fmt.Fprintf(&builder, "Proposal B (target %s, kind %s):\n%s\n\n", b.Target, b.Kind, b.Title)
	if detail := strings.TrimSpace(b.Detail); detail != "" {
		fmt.Fprintf(&builder, "%s\n", detail)
	}
	return builder.String()
}

// parseAdvisorDecision reads {"related": bool} first, then a plain yes/no
// answer. The second result reports whether anything recognizable was found.
func parseAdvisorDecision(raw string) (bool, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false, false
	}
	var payload struct {
		Related *bool `json:"related"`
	}
	if err := json.Unmarshal([]byte(trimmed), &payload); err == nil && payload.Related != nil {
		return *payload.Related, true
	}
	lowered := strings.ToLower(trimmed)
	switch {
	case strings.Contains(lowered, "unrelated"), strings.Contains(lowered, "not related"):
		return false, true
	case strings.Contains(lowered, "yes"),
		strings.Contains(lowered, "true"),
		strings.Contains(lowered, "related"):
		return true, true
	case strings.Contains(lowered, "no"), strings.Contains(lowered, "false"):
		return false, true
	default:
		return false, false
	}
}
