//! Recorre una lista JSON elemento a elemento, para que una respuesta no gaste más memoria que la
//! suya: ocho megas de `{"a":0},` ocupan unos 600 como `Value`.

use serde_json::Value;

/// Lo que ocupa como mucho un elemento: una vela, unos 140 bytes; un pago de funding, 90.
const MAX_ITEM_BYTES: usize = 4096;

/// Llama a `f` con cada elemento de la lista `body`, que tiene que ser JSON válido y nada más.
///
/// Se para en el primer error, el suyo o el de `f`. Aquí solo se buscan las comas entre
/// elementos: cada trozo lo lee entero serde_json, así que un corte mal hecho es un error, nunca otro
/// valor.
pub fn each(body: &[u8], mut f: impl FnMut(Value) -> Result<(), String>) -> Result<(), String> {
    let mut at = skip_space(body, 0);
    if body.get(at) != Some(&b'[') {
        return Err("not a JSON list".into());
    }
    at = skip_space(body, at + 1);
    if body.get(at) == Some(&b']') {
        return ends(body, at + 1);
    }
    loop {
        let end = item_end(body, at)?;
        f(serde_json::from_slice(&body[at..end]).map_err(|e| format!("not JSON ({e})"))?)?;
        match body[end] {
            b',' => at = end + 1,
            _ => return ends(body, end + 1),
        }
    }
}

/// Dónde acaba el elemento que empieza en `from`: en la coma o el corchete que lo sigue.
fn item_end(body: &[u8], from: usize) -> Result<usize, String> {
    let (mut depth, mut text, mut escaped) = (0usize, false, false);
    for (at, &c) in body.iter().enumerate().skip(from) {
        if at - from > MAX_ITEM_BYTES {
            return Err(format!("an item of more than {MAX_ITEM_BYTES} bytes"));
        }
        if text {
            match c {
                _ if escaped => escaped = false,
                b'\\' => escaped = true,
                b'"' => text = false,
                _ => {}
            }
            continue;
        }
        match c {
            b'"' => text = true,
            b'[' | b'{' => depth += 1,
            b',' | b']' if depth == 0 => return Ok(at),
            b']' | b'}' => depth = depth.checked_sub(1).ok_or("not JSON")?,
            _ => {}
        }
    }
    Err("not JSON (the list is cut)".into())
}

fn ends(body: &[u8], at: usize) -> Result<(), String> {
    if skip_space(body, at) == body.len() {
        Ok(())
    } else {
        Err("not JSON (something after the list)".into())
    }
}

fn skip_space(body: &[u8], mut at: usize) -> usize {
    while matches!(body.get(at), Some(b' ' | b'\t' | b'\n' | b'\r')) {
        at += 1;
    }
    at
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(body: &str) -> Result<Vec<Value>, String> {
        let mut items = Vec::new();
        each(body.as_bytes(), |item| {
            items.push(item);
            Ok(())
        })?;
        Ok(items)
    }

    #[test]
    fn gives_the_same_items_as_serde_json() {
        for body in [
            "[]",
            " [ ] \n",
            "[1]",
            "[1, -2.5e3 ,null,true]",
            r#"[{"a":"]},{\"","b":[1,[2,{"c":"\\"}]]},"\\\"",[[]],{}]"#,
            "[\n{\"t\": 1},\n\t{\"t\": 2}\n]\n",
            r#"["é ☃ é"]"#,
        ] {
            let whole: Vec<Value> = serde_json::from_str(body).unwrap();
            assert_eq!(read(body).unwrap(), whole, "{body}");
        }
    }

    #[test]
    fn refuses_what_serde_json_refuses() {
        for body in [
            "",
            " ",
            "[",
            "[1",
            "[1,",
            "[1,]",
            "[,1]",
            "[1 2]",
            "[1}]",
            "[{]}]",
            "[[}]",
            "[1]]",
            "[1] x",
            "[1][2]",
            r#"["a]"#,
            r#"["a\"]"#,
            r#"[{"a":1]"#,
            "[NaN]",
            "[01]",
            "{}",
            r#"{"a":[1]}"#,
            "null",
            "<html>",
        ] {
            assert!(
                serde_json::from_str::<Vec<Value>>(body).is_err(),
                "{body}: a bad test"
            );
            assert!(read(body).is_err(), "{body}");
        }
        assert!(each(b"[\"\xff\"]", |_| Ok(())).is_err());
    }

    #[test]
    fn an_item_has_a_limit_and_the_first_error_stops() {
        let long = format!("[\"{}\"]", "x".repeat(MAX_ITEM_BYTES));
        assert!(read(&long).unwrap_err().contains("more than"));
        // Miles de corchetes: ni recursión ni memoria.
        assert!(read(&"[".repeat(1_000_000)).is_err());
        let mut seen = 0;
        let stop = |_| {
            seen += 1;
            Err("enough".to_string())
        };
        assert_eq!(each(b"[1,2,3]", stop).unwrap_err(), "enough");
        assert_eq!(seen, 1);
    }
}
