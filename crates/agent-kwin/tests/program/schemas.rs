//! The published schemas: the server accepts what they accept, and every client can read them.

use std::collections::BTreeSet;

use serde_json::{Value, json};

use crate::program::{NO_SESSION, Server, listing, name, samples};

/// The keywords of the published schemas. All of them have a counterpart in the dialects of
/// function calling into which the clients translate the schemas.
const KEYWORDS: &[&str] = &[
    "$defs",
    "$ref",
    "additionalProperties",
    "anyOf",
    "default",
    "description",
    "enum",
    "exclusiveMinimum",
    "items",
    "maximum",
    "minItems",
    "minimum",
    "properties",
    "required",
    "type",
];

/// Every subschema of `schema`, itself included, with its JSON pointer.
fn subschemas<'a>(schema: &'a Value, pointer: String, found: &mut Vec<(String, &'a Value)>) {
    for (key, value) in schema.as_object().unwrap() {
        match (&**key, value) {
            ("properties" | "$defs", Value::Object(map)) => {
                for (name, sub) in map {
                    subschemas(sub, format!("{pointer}/{key}/{name}"), found);
                }
            }
            ("anyOf", Value::Array(list)) => {
                for (index, sub) in list.iter().enumerate() {
                    subschemas(sub, format!("{pointer}/{key}/{index}"), found);
                }
            }
            ("items" | "additionalProperties", Value::Object(_)) => {
                subschemas(value, format!("{pointer}/{key}"), found);
            }
            _ => {}
        }
    }
    found.push((pointer, schema));
}

fn walk(schema: &Value) -> Vec<(String, &Value)> {
    let mut found = Vec::new();
    subschemas(schema, String::new(), &mut found);
    found
}

/// `schema`, or the definition that it refers to, if there is one.
fn resolve<'a>(root: &'a Value, schema: &'a Value) -> Option<&'a Value> {
    let Some(reference) = schema.get("$ref") else { return Some(schema) };
    root["$defs"].get(reference.as_str()?.strip_prefix("#/$defs/")?)
}

/// Whether a value has the scalar type that a schema names.
fn scalar_type(name: &Value) -> Option<fn(&Value) -> bool> {
    match name.as_str()? {
        "string" => Some(Value::is_string),
        "integer" => Some(|value| value.as_f64().is_some_and(|number| number.fract() == 0.0)),
        "number" => Some(Value::is_number),
        "boolean" => Some(Value::is_boolean),
        _ => None,
    }
}

/// Whether `value` is valid. This reads the schemas as JSON Schema defines them and shares no code
/// with the program.
fn accepts(root: &Value, schema: &Value, value: &Value) -> bool {
    let bound = |limit: &Value, holds: fn(&f64, &f64) -> bool| {
        value.as_f64().is_none_or(|number| holds(&number, &limit.as_f64().unwrap()))
    };
    schema.as_object().unwrap().iter().all(|(keyword, rule)| match &**keyword {
        "$defs" | "default" | "description" => true,
        "$ref" => accepts(root, resolve(root, schema).unwrap(), value),
        "anyOf" => rule.as_array().unwrap().iter().any(|arm| accepts(root, arm, value)),
        "enum" => rule.as_array().unwrap().contains(value),
        "type" if rule == "object" => value.is_object(),
        "type" if rule == "array" => value.is_array(),
        "type" => scalar_type(rule).unwrap()(value),
        "minimum" => bound(rule, f64::ge),
        "maximum" => bound(rule, f64::le),
        "exclusiveMinimum" => bound(rule, f64::gt),
        "minItems" => {
            value.as_array().is_none_or(|items| items.len() as u64 >= rule.as_u64().unwrap())
        }
        "items" => {
            value.as_array().is_none_or(|items| items.iter().all(|item| accepts(root, rule, item)))
        }
        "required" => value.as_object().is_none_or(|fields| {
            rule.as_array().unwrap().iter().all(|key| fields.contains_key(key.as_str().unwrap()))
        }),
        "properties" => value.as_object().is_none_or(|fields| {
            fields.iter().all(|(key, field)| {
                rule.get(key).is_none_or(|property| accepts(root, property, field))
            })
        }),
        "additionalProperties" => value.as_object().is_none_or(|fields| {
            let mut others =
                fields.iter().filter(|(key, _)| schema["properties"].get(key).is_none());
            others.all(|(_, field)| rule.as_bool().unwrap_or_else(|| accepts(root, rule, field)))
        }),
        _ => panic!("unknown keyword: {keyword}"),
    })
}

// -- The server and the schemas agree --

/// The pointer of every value in `value`, itself included.
fn pointers(value: &Value, pointer: String, found: &mut Vec<String>) {
    match value {
        Value::Object(map) => {
            map.iter().for_each(|(key, sub)| pointers(sub, format!("{pointer}/{key}"), found));
        }
        Value::Array(list) => {
            let subs = list.iter().enumerate();
            subs.for_each(|(index, sub)| pointers(sub, format!("{pointer}/{index}"), found));
        }
        _ => {}
    }
    found.push(pointer);
}

/// Copies of `sample` with a key dropped, a key added to an object, or a value replaced by one of
/// each type, and whether the server may accept them although the schema does not.
fn mutations(sample: &Value, schema: &Value) -> Vec<(Value, bool)> {
    // Clients send null for a field that they leave out, and 1 for true.
    let mut lax = BTreeSet::new();
    for (_, node) in walk(schema) {
        for (name, property) in node["properties"].as_object().into_iter().flatten() {
            let required = node["required"].as_array();
            let required = required.is_some_and(|names| names.contains(&json!(name)));
            if !required && property.get("default").is_none() {
                lax.insert((name.clone(), Value::Null.to_string()));
            }
            if property["type"] == "boolean" {
                lax.insert((name.clone(), json!(1).to_string()));
            }
        }
    }

    let mut mutations = Vec::new();
    for key in sample.as_object().unwrap().keys() {
        let mut mutated = sample.clone();
        mutated.as_object_mut().unwrap().remove(key);
        mutations.push((mutated, false));
    }
    let mut all = Vec::new();
    pointers(sample, String::new(), &mut all);
    for pointer in all {
        if sample.pointer(&pointer).unwrap().is_object() {
            let mut mutated = sample.clone();
            mutated.pointer_mut(&pointer).unwrap()["bogus_key"] = json!(1);
            mutations.push((mutated, false));
        }
        let Some((_, name)) = pointer.rsplit_once('/') else { continue };
        for value in
            [json!(null), json!("s"), json!(1), json!(1.5), json!(true), json!([]), json!({})]
        {
            let may_be_lax = lax.contains(&(name.to_owned(), value.to_string()));
            let mut mutated = sample.clone();
            *mutated.pointer_mut(&pointer).unwrap() = value;
            mutations.push((mutated, may_be_lax));
        }
    }
    mutations
}

/// The error about the arguments, or `None` when the server accepted them: the call then fails for
/// want of a session or of a desktop.
fn refusal(server: &mut Server, tool: &str, arguments: &Value) -> Option<String> {
    let (failed, text) = server.call(tool, arguments);
    let refused = text.contains("Invalid arguments") || text.contains("Unknown argument");
    (failed && refused).then_some(text)
}

#[test]
fn the_server_accepts_what_the_schemas_accept() {
    let mut server = Server::start(&[]);
    let samples = samples();
    let tools = server.tools();
    assert_eq!(samples["valid"].as_object().unwrap().len(), tools.len());
    let (mut checked, mut coerced) = (0, Vec::new());
    for tool in &tools {
        let (tool, schema) = (name(tool), &tool["inputSchema"]);
        for sample in samples["invalid"][tool].as_array().into_iter().flatten() {
            assert!(!accepts(schema, schema, sample), "{tool} {sample}");
            if refusal(&mut server, tool, sample).is_none() {
                coerced.push((tool, sample.clone()));
            }
        }
        for sample in samples["valid"][tool].as_array().unwrap() {
            assert!(accepts(schema, schema, sample), "{tool} {sample}");
            assert_eq!(refusal(&mut server, tool, sample), None, "{tool} {sample}");
            if !tool.starts_with("session_") {
                assert_eq!(server.error(tool, sample), NO_SESSION, "{tool} {sample}");
            }
            for (mutated, may_be_lax) in mutations(sample, schema) {
                checked += 1;
                let refusal = refusal(&mut server, tool, &mutated);
                match (accepts(schema, schema, &mutated), &refusal) {
                    (true, None) | (false, Some(_)) => {}
                    (false, None) => assert!(may_be_lax, "accepted {tool} {mutated}"),
                    // The subset of JSON Schema that clients read has no keyword for this.
                    (true, Some(text)) => assert!(
                        text.contains("frame: needs at least one of x, y, width or height"),
                        "refused {tool} {mutated}: {text}"
                    ),
                }
            }
        }
    }
    // Clients send scalars as text, so the server reads them.
    let expected = [
        ("session_connect", json!({"enable_accessibility": "yes"})),
        ("window_place", json!({"window": {"id": "w"}, "frame": {"x": "1"}})),
    ];
    assert_eq!(coerced, expected);
    assert!(checked > 1000, "{checked}");
}

// -- Clients can read the schemas --

/// Clients translate each input schema into the function-calling dialect of their model's vendor,
/// and each dialect has only a part of JSON Schema. These rules keep to what all of them have. Each
/// returns the pointers of what breaks it.
type Rule = fn(&Value) -> Vec<String>;

const RULES: &[(&str, Rule)] = &[
    // https://platform.openai.com/docs/guides/structured-outputs
    ("the root is an object and no union", |root| {
        let union =
            ["anyOf", "oneOf", "allOf", "not", "enum"].iter().any(|key| root.get(key).is_some());
        if root["type"] != "object" || union { vec![String::new()] } else { vec![] }
    }),
    // https://platform.openai.com/docs/guides/structured-outputs
    ("an object allows no other properties", |root| {
        broken(root, |sub| sub.get("properties").is_some() && sub["additionalProperties"] != false)
    }),
    // https://ai.google.dev/api/caching#Schema (anyOf). [INFERENCE] A converter that tries the arms
    // in order cannot pick the wrong one of objects that require different keys.
    ("the arms of a union differ in their required keys", |root| {
        let mut bad = Vec::new();
        for (pointer, sub) in walk(root) {
            let Some(arms) = sub["anyOf"].as_array() else { continue };
            let mut required_sets: Vec<BTreeSet<&str>> = Vec::new();
            for (index, arm) in arms.iter().enumerate() {
                let arm = resolve(root, arm);
                let required = arm.and_then(|arm| arm["required"].as_array());
                let scalar = arm.is_some_and(|arm| {
                    pointer.ends_with("/items")
                        && scalar_type(&arm["type"]).is_some()
                        && arm.as_object().unwrap().len() == 1
                });
                match (arm, required) {
                    (Some(arm), Some(required))
                        if arm["type"] == "object"
                            && !required.is_empty()
                            && walk(arm).iter().all(|(_, inner)| inner.get("anyOf").is_none()) =>
                    {
                        let required = required.iter().map(|key| key.as_str().unwrap()).collect();
                        if required_sets.iter().any(|other| !other.is_disjoint(&required)) {
                            bad.push(format!("{pointer}/anyOf"));
                        }
                        required_sets.push(required);
                    }
                    _ if scalar => {}
                    _ => bad.push(format!("{pointer}/anyOf/{index}")),
                }
            }
        }
        bad
    }),
    // For example https://ai.google.dev/api/caching#Schema, which has enum but no const.
    ("no other keywords", |root| {
        broken(root, |sub| sub.as_object().unwrap().keys().any(|key| !KEYWORDS.contains(&&**key)))
    }),
    // https://platform.openai.com/docs/guides/structured-outputs#definitions-are-supported
    ("a reference names a definition of its schema", |root| {
        broken(root, |sub| resolve(root, sub).is_none())
    }),
    // https://json-schema.org/draft/2020-12/json-schema-validation#name-minitems
    ("minItems is a count of an array", |root| {
        broken(root, |sub| {
            sub.get("minItems").is_some_and(|min| sub["type"] != "array" || !min.is_u64())
        })
    }),
    // https://json-schema.org/draft/2020-12/json-schema-validation#name-validation-keywords-for-num
    ("bounds are numbers of a number", |root| {
        broken(root, |sub| {
            let bounds = ["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"];
            let mut bounds = bounds.iter().filter_map(|key| sub.get(key)).peekable();
            let number = sub["type"] == "integer" || sub["type"] == "number";
            bounds.peek().is_some() && !(number && bounds.all(Value::is_number))
        })
    }),
    // https://ai.google.dev/api/caching#Schema declares an enum with its type.
    ("an enum has a type, and values of it", |root| {
        broken(root, |sub| {
            let Some(values) = sub.get("enum") else { return false };
            let (values, is_type) = (values.as_array(), scalar_type(&sub["type"]));
            !values
                .zip(is_type)
                .is_some_and(|(values, is_type)| !values.is_empty() && values.iter().all(is_type))
        })
    }),
    // https://json-schema.org/draft/2020-12/json-schema-validation#name-required
    // [INFERENCE] Converters that rebuild objects from their properties drop other names.
    ("a required key is a property", |root| {
        broken(root, |sub| {
            let mut required = sub["required"].as_array().into_iter().flatten();
            required.any(|key| sub["properties"].get(key.as_str().unwrap()).is_none())
        })
    }),
    // [INFERENCE] Converters differ on null and on lists of types. Omission means null here.
    ("no null type and no list of types", |root| {
        broken(root, |sub| sub["type"] == "null" || sub["type"].is_array())
    }),
];

fn broken(root: &Value, breaks: impl Fn(&Value) -> bool) -> Vec<String> {
    let all = walk(root).into_iter();
    all.filter(|(_, sub)| breaks(sub)).map(|(pointer, _)| pointer).collect()
}

/// The rules that `schema` breaks.
fn broken_rules(schema: &Value) -> Vec<(&str, Vec<String>)> {
    let rules = RULES.iter().map(|(rule, check)| (*rule, check(schema)));
    rules.filter(|(_, pointers)| !pointers.is_empty()).collect()
}

#[test]
fn every_client_can_read_the_schemas() {
    for tool in listing(&[]) {
        assert_eq!(broken_rules(&tool["inputSchema"]), [], "{}", name(&tool));
    }
}

/// Each schema breaks the rule at its place in `RULES`, and no other.
#[test]
fn every_rule_finds_what_breaks_it() {
    let with = |property: Value| {
        json!({
            "type": "object",
            "properties": {"a": property},
            "required": ["a"],
            "additionalProperties": false,
        })
    };
    let arm = |keys: &[&str]| {
        let properties: Value = keys.iter().map(|key| (*key, json!({"type": "integer"}))).collect();
        json!({
            "type": "object",
            "properties": properties,
            "required": keys,
            "additionalProperties": false,
        })
    };
    let mut undeclared = with(json!({"type": "string"}));
    undeclared["required"] = json!(["a", "b"]);
    let schemas = [
        json!({"anyOf": [arm(&["a"]), arm(&["b"])]}),
        json!({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}),
        with(json!({"anyOf": [arm(&["x"]), arm(&["x", "y"])]})),
        with(json!({"type": "string", "const": "x"})),
        with(json!({"$ref": "#/$defs/Missing"})),
        with(json!({"type": "string", "minItems": 1})),
        with(json!({"type": "string", "minimum": 1})),
        with(json!({"enum": ["x", "y"]})),
        undeclared,
        with(json!({"type": ["string", "null"]})),
    ];
    assert_eq!(schemas.len(), RULES.len());
    for (schema, (rule, _)) in schemas.iter().zip(RULES) {
        let broken: Vec<_> = broken_rules(schema).into_iter().map(|(rule, _)| rule).collect();
        assert_eq!(broken, [*rule], "{schema}");
    }
}
