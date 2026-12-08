#!/usr/bin/env bash
# Verifies that the top workflow-info box on the workflow detail page
# (frontend/src/components/WorkflowDetail.tsx) renders the workflow Name,
# Status and Description as separate labeled block elements — a small label
# element followed by its own value block — rather than one unformatted blob
# of text. Asserts at least four styled (workflow-info-*) elements and that
# the label/value classes are actually styled as blocks in the stylesheet.
# Exits non-zero on any failed assertion.
set -u

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
info_file="$repo_root/frontend/src/components/WorkflowDetail.tsx"
css_file="$repo_root/frontend/src/index.css"

fail() {
  echo "FAIL: $1" >&2
  exit 1
}

[ -f "$info_file" ] || fail "workflow-info source file not found: $info_file"
[ -f "$css_file" ] || fail "stylesheet not found: $css_file"

# Flatten newlines so multi-line JSX elements still match as one stream.
flat="$(tr '\n' ' ' < "$info_file")"

# 1. Each of Name, Status and Description must appear as a dedicated label
#    element (class workflow-info-label) immediately followed by its own
#    block-level value element (h1/div/p with a workflow-info-* class).
for label in Name Status Description; do
  case "$label" in
    Name)        value_tag='h1' ;;
    Status)      value_tag='div' ;;
    Description) value_tag='p' ;;
  esac
  if ! printf '%s' "$flat" | grep -Eq "<span className=\"workflow-info-label\">${label}</span> *<${value_tag} className=\"workflow-info-[a-z-]+\""; then
    fail "'${label}' is not rendered as a separate labeled block (label element followed by a <${value_tag}> value block) in $info_file"
  fi
done

# 2. The three labeled blocks must be distinct sibling blocks, each wrapped in
#    its own workflow-info-field container (not one run-on element).
field_count="$(printf '%s' "$flat" | grep -Eo 'className="workflow-info-field"' | wc -l)"
if [ "$field_count" -lt 3 ]; then
  fail "expected at least 3 separate workflow-info-field blocks (Name/Status/Description), found $field_count in $info_file"
fi

# 3. At least four styled elements: the box must carry the workflow-info
#    styling hooks (box, fields, labels, value blocks) in the source file.
styled_count="$(printf '%s' "$flat" | grep -Eo 'className="workflow-info[a-z-]*' | wc -l)"
if [ "$styled_count" -lt 4 ]; then
  fail "expected at least 4 styled workflow-info-* elements in $info_file, found $styled_count"
fi

# 4. The classes must actually be styled as blocks in the stylesheet: the
#    label is display:block and each field is a block-level flex column.
if ! tr '\n' ' ' < "$css_file" | grep -Eq '\.workflow-info-label *\{[^}]*display: *block'; then
  fail ".workflow-info-label is not styled as display:block in $css_file"
fi
if ! tr '\n' ' ' < "$css_file" | grep -Eq '\.workflow-info-field *\{[^}]*display: *flex'; then
  fail ".workflow-info-field is not styled as a block-level flex container in $css_file"
fi
if ! tr '\n' ' ' < "$css_file" | grep -Eq '\.workflow-info *\{[^}]*display: *flex'; then
  fail ".workflow-info box is not styled as a block-level flex container in $css_file"
fi

# 5. Neither verified file may contain leftover git conflict markers.
for f in "$info_file" "$css_file"; do
  if grep -qE '^(<{7}|={7}|>{7})( |$)' "$f"; then
    fail "git conflict markers left in $f"
  fi
done

echo "PASS: $info_file renders Name, Status and Description as separate labeled block elements ($field_count fields, $styled_count styled elements), styled as blocks in $css_file."
exit 0
