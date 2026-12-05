package improvementanalysis

import (
	"context"
	"fmt"
	"strings"
	"time"
)

// Default thresholds for the text comparison. DuplicateThreshold is where two
// improvements are the same proposal worded differently and one is simply
// dropped; RelatedThreshold is where they describe the same underlying change
// and are merged into one larger improvement. The advisory band is the window
// below RelatedThreshold in which an Advisor, if configured, gets to vote.
const (
	DefaultDuplicateThreshold = 0.90
	DefaultRelatedThreshold   = 0.55
	DefaultAdvisoryBand       = 0.20
)

// Options configures one analysis pass. Use the With* helpers; the zero value
// is a valid text-only, non-persisting pass.
type Options struct {
	// Store is where the compacted list is persisted and, when AnalyzeImprovements
	// is called with no slice, where the queue is read from.
	Store Store
	// Advisor optionally settles borderline pairs with a language model.
	Advisor Advisor
	// DuplicateThreshold, RelatedThreshold and AdvisoryBand tune the grouping;
	// zero means the Default* constant.
	DuplicateThreshold float64
	RelatedThreshold   float64
	AdvisoryBand       float64
	// Now supplies timestamps for records that do not carry one.
	Now func() time.Time
}

// Option mutates Options.
type Option func(*Options)

// WithStore persists the compacted list into store and scans it when no
// improvements are passed explicitly.
func WithStore(store Store) Option { return func(o *Options) { o.Store = store } }

// WithAdvisor enables LLM-assisted grouping of borderline pairs.
func WithAdvisor(advisor Advisor) Option { return func(o *Options) { o.Advisor = advisor } }

// WithThresholds sets the duplicate and related cut-offs.
func WithThresholds(duplicate, related float64) Option {
	return func(o *Options) {
		o.DuplicateThreshold = duplicate
		o.RelatedThreshold = related
	}
}

// WithAdvisoryBand sets how far below the related threshold the advisor is asked.
func WithAdvisoryBand(band float64) Option { return func(o *Options) { o.AdvisoryBand = band } }

// WithClock overrides the clock used for records without a timestamp.
func WithClock(now func() time.Time) Option { return func(o *Options) { o.Now = now } }

func (o *Options) apply(opts []Option) {
	o.DuplicateThreshold = DefaultDuplicateThreshold
	o.RelatedThreshold = DefaultRelatedThreshold
	o.AdvisoryBand = DefaultAdvisoryBand
	o.Now = time.Now
	for _, opt := range opts {
		if opt != nil {
			opt(o)
		}
	}
	if o.DuplicateThreshold <= 0 {
		o.DuplicateThreshold = DefaultDuplicateThreshold
	}
	if o.RelatedThreshold <= 0 {
		o.RelatedThreshold = DefaultRelatedThreshold
	}
	if o.AdvisoryBand < 0 {
		o.AdvisoryBand = DefaultAdvisoryBand
	}
	if o.Now == nil {
		o.Now = time.Now
	}
}

func (o *Options) validate() error {
	if o.RelatedThreshold > o.DuplicateThreshold {
		return fmt.Errorf("improvementanalysis: related threshold %.2f must not exceed duplicate threshold %.2f",
			o.RelatedThreshold, o.DuplicateThreshold)
	}
	return nil
}

// Result is what one analysis pass did.
type Result struct {
	// Scanned counts the improvements read in, Skipped those outside the
	// compaction scope (blank or already terminal).
	Scanned int
	Skipped int
	// Duplicates counts improvements dropped as the same proposal; Merges
	// counts improvements absorbed into a larger one.
	Duplicates int
	Merges     int
	// Persisted counts records written back through the configured Store,
	// and Removed the absorbed members deleted from it once their group's
	// consolidated record was saved.
	Persisted int
	Removed   int
	// Consolidated is the compacted list, in scan order of each group's first
	// member: duplicates collapsed, related improvements merged with their
	// SourceIDs lineage, unrelated improvements untouched.
	Consolidated []Improvement
	// Warnings records non-fatal problems, such as an advisor call that failed.
	Warnings []string
}

// Merged reports how many entries of the compacted list carry lineage.
func (r *Result) Merged() int {
	var count int
	for _, imp := range r.Consolidated {
		if len(imp.SourceIDs) > 1 {
			count++
		}
	}
	return count
}

// AnalyzeImprovements is the entry point of the self-improvement analysis
// service: scan the collected improvements, detect duplicates and related
// items, and emit the compacted list.
//
// When improvements is empty and a Store is configured, the queue is read from
// the store, so a scheduled pass needs no arguments. Grouping never crosses
// targets: a proposal for clams and one for claudio are different work even
// when they read alike. Nothing raises for a bad record — blank and terminal
// improvements are skipped and counted — and an advisor failure degrades to
// text-only grouping with a warning rather than aborting the pass.
func AnalyzeImprovements(ctx context.Context, improvements []Improvement, opts ...Option) (*Result, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	var options Options
	options.apply(opts)
	if err := options.validate(); err != nil {
		return nil, err
	}

	records := improvements
	if len(records) == 0 && options.Store != nil {
		loaded, err := options.Store.List(ctx, StatusPending)
		if err != nil {
			return nil, fmt.Errorf("improvementanalysis: scan collected improvements: %w", err)
		}
		records = loaded
	}

	result := &Result{Scanned: len(records)}
	candidates := make([]Improvement, 0, len(records))
	for _, record := range records {
		if strings.TrimSpace(record.Title) == "" || strings.TrimSpace(record.Target) == "" {
			result.Skipped++
			continue
		}
		if record.IsTerminal() {
			result.Skipped++
			continue
		}
		candidates = append(candidates, record)
	}
	if len(candidates) == 0 {
		return result, nil
	}

	groups := group(ctx, candidates, options, result)

	consolidated := make([]Improvement, 0, len(groups))
	var absorbed []Improvement
	for _, cluster := range groups {
		canonical := candidates[cluster.members[0]]
		if len(cluster.members) == 1 {
			// Unrelated: pass through unchanged, no lineage.
			consolidated = append(consolidated, canonical)
			continue
		}
		members := make([]Improvement, 0, len(cluster.members))
		for _, index := range cluster.members {
			members = append(members, candidates[index])
		}
		if cluster.related {
			result.Merges += len(members) - 1
		} else {
			result.Duplicates += len(members) - 1
		}
		absorbed = append(absorbed, members[1:]...)
		consolidated = append(consolidated, collapse(canonical, members, cluster.related, options.Now()))
	}
	result.Consolidated = consolidated

	if options.Store != nil {
		for _, imp := range consolidated {
			record := imp.normalized(options.Now())
			if err := options.Store.Save(ctx, record); err != nil {
				return result, err
			}
			result.Persisted++
		}
		// The absorbed members are now represented by their group's
		// consolidated record; leaving them queued would undo the compaction
		// and a re-scan would collapse them all over again. Stores that
		// implement Deleter shed them; others keep the compacted list as the
		// authoritative response.
		if deleter, ok := options.Store.(Deleter); ok {
			for _, imp := range absorbed {
				if err := deleter.Delete(ctx, imp); err != nil {
					return result, err
				}
				result.Removed++
			}
		}
	}
	return result, nil
}

// groupSet is one cluster of improvements that describe the same thing.
type groupSet struct {
	members []int
	// related marks a merge (fold the bodies together) as opposed to a pure
	// duplicate set (keep the canonical body, drop the rest).
	related bool
}

// group clusters candidates by dedupe key and text similarity, returning the
// groups in order of first appearance.
func group(ctx context.Context, candidates []Improvement, options Options, result *Result) []groupSet {
	uf := newUnionFind(len(candidates))
	// A related link is recorded as an edge rather than a flag on a root,
	// because later unions move roots around; the flags are resolved once the
	// sets are final.
	var relatedEdges [][2]int

	link := func(a, b int, related bool) {
		uf.union(a, b)
		if related {
			relatedEdges = append(relatedEdges, [2]int{a, b})
		}
	}

	seen := make(map[string]int, len(candidates))
	for i := range candidates {
		key := candidates[i].Key()
		if first, ok := seen[key]; ok {
			link(first, i, false)
			continue
		}
		seen[key] = i
	}

	for i := 0; i < len(candidates); i++ {
		for j := i + 1; j < len(candidates); j++ {
			if uf.find(i) == uf.find(j) {
				continue
			}
			if !sameScope(candidates[i], candidates[j]) {
				continue
			}
			score := Similarity(candidates[i].Body(), candidates[j].Body())
			switch {
			case score >= options.DuplicateThreshold:
				link(i, j, false)
			case score >= options.RelatedThreshold:
				link(i, j, true)
			case options.Advisor != nil && score >= options.RelatedThreshold-options.AdvisoryBand:
				related, err := options.Advisor.Related(ctx, candidates[i], candidates[j])
				if err != nil {
					result.Warnings = append(result.Warnings, fmt.Sprintf(
						"advisor skipped %s and %s: %v", candidates[i].ResolvedID(), candidates[j].ResolvedID(), err))
					continue
				}
				if related {
					link(i, j, true)
				}
			}
		}
	}

	order := make([]int, 0, len(candidates))
	buckets := make(map[int][]int, len(candidates))
	for i := range candidates {
		root := uf.find(i)
		if _, ok := buckets[root]; !ok {
			order = append(order, root)
		}
		buckets[root] = append(buckets[root], i)
	}

	relatedRoot := make(map[int]bool, len(relatedEdges))
	for _, edge := range relatedEdges {
		relatedRoot[uf.find(edge[0])] = true
	}

	groups := make([]groupSet, 0, len(order))
	for _, root := range order {
		groups = append(groups, groupSet{members: buckets[root], related: relatedRoot[root]})
	}
	return groups
}

// sameScope reports whether two improvements may be compared at all. Different
// targets are different codebases, and a proposal that already has an issue
// (filed) is out of reach; kinds are allowed to differ, because the same defect
// gets reported as a bugfix by one feed and as an enhancement by another.
func sameScope(a, b Improvement) bool {
	return strings.EqualFold(strings.TrimSpace(a.Target), strings.TrimSpace(b.Target))
}

// collapse folds a group into one record. A duplicate group keeps the
// canonical text; a related group becomes a single larger improvement whose
// body carries every member's detail. Either way SourceIDs names every
// improvement that went in, canonical first.
func collapse(canonical Improvement, members []Improvement, related bool, now time.Time) Improvement {
	out := canonical.normalized(now)
	out.SourceIDs = lineage(members)
	out.Evidence = evidenceFor(canonical, members, related)
	if related {
		out.Detail = mergeDetail(members)
	}
	return out
}

// lineage lists every member identifier, canonical first, deduped.
func lineage(members []Improvement) []string {
	out := make([]string, 0, len(members))
	seen := make(map[string]struct{}, len(members))
	for _, member := range members {
		id := member.ResolvedID()
		if id == "" {
			continue
		}
		if _, ok := seen[id]; ok {
			continue
		}
		seen[id] = struct{}{}
		out = append(out, id)
	}
	return out
}

// evidenceFor renders the lineage as evidence entries, one per absorbed
// member, so the stored row explains itself without re-running the analysis.
func evidenceFor(canonical Improvement, members []Improvement, related bool) []EvidenceEntry {
	entries := make([]EvidenceEntry, 0, len(members))
	for _, member := range members {
		isCanonical := member.ResolvedID() == canonical.ResolvedID()
		entries = append(entries, EvidenceEntry{
			SourceID:   member.ResolvedID(),
			Title:      strings.TrimSpace(member.Title),
			Source:     member.Source,
			WorkflowID: member.WorkflowID,
			Detail:     strings.TrimSpace(member.Detail),
			Merged:     related && !isCanonical,
		})
	}
	return entries
}

// mergeDetail builds the larger improvement: the canonical body first, then
// every other member's body under a heading naming its lineage id, skipping
// text the canonical already says.
func mergeDetail(members []Improvement) string {
	parts := make([]string, 0, len(members))
	seen := make(map[string]struct{}, len(members))
	canonical := members[0]
	if detail := strings.TrimSpace(canonical.Detail); detail != "" {
		parts = append(parts, detail)
		seen[NormalizeText(detail)] = struct{}{}
	}
	for _, member := range members[1:] {
		detail := strings.TrimSpace(member.Detail)
		normalized := NormalizeText(detail)
		if normalized == "" {
			if _, ok := seen[NormalizeText(member.Title)]; ok || NormalizeText(member.Title) == "" {
				continue
			}
			detail = strings.TrimSpace(member.Title)
			normalized = NormalizeText(detail)
		}
		if _, ok := seen[normalized]; ok {
			continue
		}
		seen[normalized] = struct{}{}
		parts = append(parts, fmt.Sprintf("Merged from %s (%s):\n%s",
			member.ResolvedID(), strings.TrimSpace(member.Title), detail))
	}
	return strings.Join(parts, "\n\n")
}

// unionFind keeps transitive merges together: if A relates to B and B to C,
// all three belong to one improvement.
type unionFind struct{ parent []int }

func newUnionFind(n int) *unionFind {
	parent := make([]int, n)
	for i := range parent {
		parent[i] = i
	}
	return &unionFind{parent: parent}
}

func (u *unionFind) find(i int) int {
	for u.parent[i] != i {
		u.parent[i] = u.parent[u.parent[i]]
		i = u.parent[i]
	}
	return i
}

func (u *unionFind) union(a, b int) {
	ra, rb := u.find(a), u.find(b)
	if ra == rb {
		return
	}
	if ra < rb {
		u.parent[rb] = ra
		return
	}
	u.parent[ra] = rb
}
