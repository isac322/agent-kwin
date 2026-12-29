//! How values are written in the texts of the tools, and how a command line is read.
//!
//! A string in a result or an error is a JSON string ([`quoted`]). Where quotes would only be
//! noise, [`bare_field`] and [`prose_field`] leave them out, unless the string could then pass
//! for output of this program.

use std::borrow::Cow;

use serde_json::Value;

/// Caller text up to this length is echoed; longer text only as its length, so a
/// large payload does not come back into the client's context.
const ECHO_MAX_CHARS: usize = 200;

/// Echoes caller text in a result: quoted, or `<N characters>` when long.
pub fn text_echo(text: &str) -> String {
    let chars = text.chars().count();
    if chars <= ECHO_MAX_CHARS { quoted(text) } else { format!("<{chars} characters>") }
}

/// A JSON string on one line, unable to end its own quotes.
///
/// Escapes only what could fake structure or reorder the line. Everything else, such as emoji
/// joiners and no-break spaces, stays readable.
pub fn quoted(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for c in text.chars() {
        match c {
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '"' | '\\' => {
                out.push('\\');
                out.push(c);
            }
            // All of these have four hexadecimal digits at most.
            c if breaks_line(c) => out.push_str(&format!("\\u{:04x}", u32::from(c))),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// A JSON value whose strings are all [`quoted`].
pub fn json(value: &Value) -> String {
    match value {
        Value::String(text) => quoted(text),
        Value::Array(items) => {
            let items: Vec<String> = items.iter().map(json).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(fields) => {
            let fields: Vec<String> = fields
                .iter()
                .map(|(name, value)| format!("{}: {}", quoted(name), json(value)))
                .collect();
            format!("{{{}}}", fields.join(", "))
        }
        Value::Null | Value::Bool(_) | Value::Number(_) => value.to_string(),
    }
}

/// A JSON list of strings.
pub fn quoted_list(items: &[String]) -> String {
    let items: Vec<String> = items.iter().map(|item| quoted(item)).collect();
    format!("[{}]", items.join(", "))
}

/// An app-chosen string printed without quotes, such as a role, an action or an app id. One that
/// contains a delimiter of the surrounding text is [`quoted`].
pub fn bare_field(text: &str) -> Cow<'_, str> {
    quoted_if(text, |c| matches!(c, '(' | ')' | '{' | '}' | ',' | ';' | '=' | '@'))
}

/// Comma-separated [`bare_field`]s.
pub fn bare_list(names: &[String]) -> String {
    let names: Vec<_> = names.iter().map(|name| bare_field(name)).collect();
    names.join(", ")
}

/// App-chosen prose, such as an error message. Unlike in a [`bare_field`], ordinary punctuation
/// stays bare; only what an element or window line is made of makes it [`quoted`].
pub fn prose_field(text: &str) -> Cow<'_, str> {
    quoted_if(text, |_| false)
}

fn quoted_if(text: &str, is_delimiter: impl Fn(char) -> bool) -> Cow<'_, str> {
    let unsafe_char = |c| matches!(c, '"' | '\\' | '[' | ']') || breaks_line(c) || is_delimiter(c);
    if text.contains(unsafe_char) { Cow::Owned(quoted(text)) } else { Cow::Borrowed(text) }
}

/// Control characters, line separators and the characters that reorder the text around them.
fn breaks_line(c: char) -> bool {
    c.is_control()
        || matches!(
            c,
            '\u{2028}'
                | '\u{2029}'
                | '\u{61c}'
                | '\u{200e}'
                | '\u{200f}'
                | '\u{202a}'..='\u{202e}'
                | '\u{2066}'..='\u{2069}'
        )
}

/// `%g` of printf: six significant digits without trailing zeros.
pub fn fmt_g(value: f64) -> String {
    if !value.is_finite() {
        return value.to_string();
    }
    // The exponent after rounding to six digits decides between the two notations.
    let scientific = format!("{value:.5e}");
    let (mantissa, exponent) = scientific.split_once('e').expect("`e` writes an exponent");
    let exponent: i32 = exponent.parse().expect("an exponent is a number");
    if (-4..6).contains(&exponent) {
        let decimals = usize::try_from(5 - exponent).unwrap_or(0);
        strip_zeros(&format!("{value:.decimals$}")).to_owned()
    } else {
        format!("{}e{exponent:+03}", strip_zeros(mantissa))
    }
}

fn strip_zeros(digits: &str) -> &str {
    if digits.contains('.') { digits.trim_end_matches('0').trim_end_matches('.') } else { digits }
}

/// Split a command line into words, with the quotes and backslashes of a POSIX shell.
///
/// Nothing else is special. The `shlex` crate also starts comments at `#` and unescapes `$` and
/// backquotes inside double quotes, which would change a text to type.
pub fn split_words(text: &str) -> Result<Vec<String>, &'static str> {
    const NOTHING_ESCAPED: &str = "a backslash ends it";
    let mut words = Vec::new();
    // `None` between words, so that a quoted empty word still counts as one.
    let mut word: Option<String> = None;
    let mut chars = text.chars();
    while let Some(c) = chars.next() {
        match c {
            ' ' | '\t' | '\r' | '\n' => words.extend(word.take()),
            '\\' => word.get_or_insert_default().push(chars.next().ok_or(NOTHING_ESCAPED)?),
            '\'' | '"' => {
                let word = word.get_or_insert_default();
                loop {
                    match chars.next().ok_or("a quote is not closed")? {
                        end if end == c => break,
                        '\\' if c == '"' => {
                            let escaped = chars.next().ok_or(NOTHING_ESCAPED)?;
                            if !matches!(escaped, '"' | '\\') {
                                word.push('\\');
                            }
                            word.push(escaped);
                        }
                        other => word.push(other),
                    }
                }
            }
            other => word.get_or_insert_default().push(other),
        }
    }
    words.extend(word);
    Ok(words)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quoted_strings_are_json_on_one_line() {
        for (text, expected) in [
            ("", r#""""#),
            ("Datei öffnen... (1) it's", r#""Datei öffnen... (1) it's""#),
            ("\u{200d} a\u{a0}b", "\"\u{200d} a\u{a0}b\""),
            ("a\n- [button] \"b\"", r#""a\n- [button] \"b\"""#),
            (r#"\""#, r#""\\\"""#),
            ("\r\t\0\u{1b}\u{85}\u{2028}\u{2029}", r#""\r\t\u0000\u001b\u0085\u2028\u2029""#),
            ("\u{61c}\u{200f}\u{202e}\u{2066}", r#""\u061c\u200f\u202e\u2066""#),
        ] {
            assert_eq!(quoted(text), expected);
            assert_eq!(serde_json::from_str::<String>(expected).unwrap(), text);
        }
    }

    #[test]
    fn bare_and_prose_fields_are_quoted_only_when_they_could_fake_structure() {
        for text in
            ["", "org.kde.kate", "push button", "window-zoo", "Öffnen - 日本語", "it's: a/b"]
        {
            assert!(matches!(bare_field(text), Cow::Borrowed(_)), "{text}");
            assert_eq!(bare_field(text), text);
            assert_eq!(prose_field(text), text);
        }
        for text in ["a, b", "a (b)", "a; b", "{id}", "a=b", "a @ b"] {
            assert_eq!(bare_field(text), quoted(text));
            assert_eq!(prose_field(text), text);
        }
        for text in ["a]", "[a", "a\"b", "a\\b", "a\nb", "a\u{2029}b", "a\u{202e}b"] {
            assert_eq!(bare_field(text), quoted(text));
            assert_eq!(prose_field(text), quoted(text));
        }
    }

    #[test]
    fn json_quotes_every_string() {
        let value = serde_json::json!({"a\u{2028}b": [1, null, true, "c\u{202e}\n"], "d": {}});
        assert_eq!(json(&value), r#"{"a\u2028b": [1, null, true, "c\u202e\n"], "d": {}}"#);
    }

    #[test]
    fn a_list_is_json() {
        assert_eq!(quoted_list(&[]), "[]");
        assert_eq!(quoted_list(&["a".to_owned(), "b\"s".to_owned()]), r#"["a", "b\"s"]"#);
    }

    #[test]
    fn numbers_have_six_significant_digits() {
        for (value, expected) in [
            (0.0, "0"),
            (-0.0, "-0"),
            (1.0, "1"),
            (12.5, "12.5"),
            (100.0, "100"),
            (1.0 / 3.0, "0.333333"),
            (2.0 / 3.0, "0.666667"),
            (999_999.5, "1e+06"),
            (123_456.0, "123456"),
            (1_234_567.0, "1.23457e+06"),
            (0.0001, "0.0001"),
            (0.000_012_345_67, "1.23457e-05"),
            (1e100, "1e+100"),
            (-2.5, "-2.5"),
            (f64::NEG_INFINITY, "-inf"),
        ] {
            assert_eq!(fmt_g(value), expected);
        }
    }

    #[test]
    fn text_echo_is_bounded_by_characters_not_bytes() {
        for c in ["a", "é", "한"] {
            let at_limit = c.repeat(200);
            assert_eq!(text_echo(&at_limit), format!("\"{at_limit}\""));
            assert_eq!(text_echo(&c.repeat(201)), "<201 characters>");
        }
        assert_eq!(text_echo("Ab\tc\n"), r#""Ab\tc\n""#);
    }

    #[test]
    fn words_follow_the_quotes_of_a_shell_and_nothing_else() {
        let cases: &[(&str, &[&str])] = &[
            ("", &[]),
            ("a=1  b=2", &["a=1", "b=2"]),
            ("text=a #b", &["text=a", "#b"]),
            (r#"text="\$5 \"x\" \\""#, &[r#"text=\$5 "x" \"#]),
            (r"text='a\b'", &[r"text=a\b"]),
            (r"text=a\ b", &["text=a b"]),
            ("text='' ''", &["text=", ""]),
        ];
        for (text, expected) in cases {
            assert_eq!(split_words(text).unwrap(), *expected, "{text}");
        }
        assert_eq!(split_words("a\\"), Err("a backslash ends it"));
        assert_eq!(split_words("\"a\\"), Err("a backslash ends it"));
        assert_eq!(split_words("a 'b"), Err("a quote is not closed"));
    }
}
