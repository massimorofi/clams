package improvementanalysis

import (
	"strings"
	"unicode"
)

// stopWords are the connectives that carry no signal when deciding whether two
// improvements ask for the same change. They are dropped before comparison, so
// "Add retry to the client" and "client should retry" line up.
var stopWords = map[string]struct{}{
	"a": {}, "about": {}, "an": {}, "and": {}, "are": {}, "as": {}, "at": {},
	"be": {}, "because": {}, "but": {}, "by": {}, "can": {}, "could": {},
	"did": {}, "do": {}, "does": {}, "for": {}, "from": {}, "had": {}, "has": {},
	"have": {}, "how": {}, "if": {}, "in": {}, "into": {}, "is": {}, "it": {},
	"its": {}, "may": {}, "must": {}, "not": {}, "of": {}, "on": {}, "or": {},
	"our": {}, "should": {}, "so": {}, "than": {}, "that": {}, "the": {},
	"their": {}, "them": {}, "then": {}, "this": {}, "to": {}, "too": {},
	"was": {}, "we": {}, "were": {}, "when": {}, "where": {}, "which": {},
	"who": {}, "why": {}, "will": {}, "with": {}, "would": {},
}

// NormalizeText folds free text into a comparable form: case-folded, split on
// anything that is not a letter or a digit, stop words dropped and the
// remaining tokens joined by single spaces. It is the Go counterpart of
// normalize_title() in clams.improvements.analyzer, widened to whole bodies.
func NormalizeText(s string) string {
	fields := strings.FieldsFunc(strings.ToLower(s), func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsDigit(r)
	})
	out := make([]string, 0, len(fields))
	for _, field := range fields {
		if _, stop := stopWords[field]; stop {
			continue
		}
		out = append(out, field)
	}
	return strings.Join(out, " ")
}

// Tokens returns the normalized token slice of s.
func Tokens(s string) []string {
	normalized := NormalizeText(s)
	if normalized == "" {
		return nil
	}
	return strings.Fields(normalized)
}

// Similarity scores how much two normalized texts ask for, in range [0, 1].
// It is the better of token-set overlap (robust to reordering and to extra
// prose) and a rune-level edit-distance ratio (robust to typos and to short
// paraphrases that share few exact words).
func Similarity(a, b string) float64 {
	na, nb := NormalizeText(a), NormalizeText(b)
	switch {
	case na == "" || nb == "":
		return 0
	case na == nb:
		return 1
	}
	score := jaccard(strings.Fields(na), strings.Fields(nb))
	if ratio := levenshteinRatio(na, nb); ratio > score {
		score = ratio
	}
	return score
}

// jaccard is |intersection| / |union| over the distinct tokens of each side.
func jaccard(a, b []string) float64 {
	setA := tokenSet(a)
	setB := tokenSet(b)
	if len(setA) == 0 || len(setB) == 0 {
		return 0
	}
	var intersection int
	for token := range setA {
		if _, ok := setB[token]; ok {
			intersection++
		}
	}
	union := len(setA) + len(setB) - intersection
	if union == 0 {
		return 0
	}
	return float64(intersection) / float64(union)
}

func tokenSet(in []string) map[string]struct{} {
	set := make(map[string]struct{}, len(in))
	for _, value := range in {
		set[value] = struct{}{}
	}
	return set
}

// levenshteinRatio is 1 - distance/maxLen over runes.
func levenshteinRatio(a, b string) float64 {
	ra, rb := []rune(a), []rune(b)
	longest := len(ra)
	if len(rb) > longest {
		longest = len(rb)
	}
	if longest == 0 {
		return 0
	}
	return 1 - float64(levenshtein(ra, rb))/float64(longest)
}

// levenshtein is the classic two-row edit distance.
func levenshtein(a, b []rune) int {
	if len(a) == 0 {
		return len(b)
	}
	if len(b) == 0 {
		return len(a)
	}
	prev := make([]int, len(b)+1)
	curr := make([]int, len(b)+1)
	for j := range prev {
		prev[j] = j
	}
	for i := 1; i <= len(a); i++ {
		curr[0] = i
		for j := 1; j <= len(b); j++ {
			cost := 1
			if a[i-1] == b[j-1] {
				cost = 0
			}
			min := prev[j] + 1
			if left := curr[j-1] + 1; left < min {
				min = left
			}
			if diag := prev[j-1] + cost; diag < min {
				min = diag
			}
			curr[j] = min
		}
		prev, curr = curr, prev
	}
	return prev[len(b)]
}
