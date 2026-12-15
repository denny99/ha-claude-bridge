// Enforces Conventional Commits (Angular preset), matching the commit types
// that python-semantic-release's `commit_parser = "conventional"` (see
// `[tool.semantic_release]` in pyproject.toml) actually understands:
// semantic_release.commit_parser.conventional.ConventionalCommitParserOptions.allowed_tags ==
// ('feat', 'fix', 'perf', 'build', 'chore', 'ci', 'docs', 'style', 'refactor', 'test')
//
// @commitlint/config-conventional additionally allows 'revert' by default,
// but python-semantic-release's angular parser does NOT include 'revert' in
// its allowed_tags — such a commit would be treated as non-conventional
// (ignored entirely, not even logged) rather than as a deliberate no-release
// commit like 'chore'/'docs'. The override below drops 'revert' so commitlint
// never green-lights a commit type the release tool silently discards.
export default {
  extends: ['@commitlint/config-conventional'],
  rules: {
    'type-enum': [
      2,
      'always',
      ['feat', 'fix', 'perf', 'build', 'chore', 'ci', 'docs', 'style', 'refactor', 'test'],
    ],
  },
};
