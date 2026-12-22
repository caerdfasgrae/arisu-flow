//! Optional Rust native accelerator for Arisu Computer Use hot-paths.
//! Built into precompiled wheels via GitHub Actions (`maturin`); Python fallback stays active.

use pyo3::prelude::*;

/// Compute mean absolute luma difference and changed pixel bounding box in a single pass.
#[pyfunction]
fn compute_luma_diff_fast(
    prev: &[u8],
    curr: &[u8],
    width: usize,
    height: usize,
    threshold: u8,
) -> PyResult<(f64, Option<(usize, usize, usize, usize)>)> {
    let expected = width.saturating_mul(height);
    if expected == 0 || prev.len() != expected || curr.len() != expected {
        return Ok((0.0, None));
    }

    let mut total_diff: u64 = 0;
    let mut min_x = width;
    let mut min_y = height;
    let mut max_x: usize = 0;
    let mut max_y: usize = 0;
    let mut found = false;

    for y in 0..height {
        let row_offset = y * width;
        for x in 0..width {
            let idx = row_offset + x;
            let d = prev[idx].abs_diff(curr[idx]);
            total_diff += u64::from(d);
            if d >= threshold {
                found = true;
                if x < min_x {
                    min_x = x;
                }
                if y < min_y {
                    min_y = y;
                }
                if x + 1 > max_x {
                    max_x = x + 1;
                }
                if y + 1 > max_y {
                    max_y = y + 1;
                }
            }
        }
    }

    let mean_diff = (total_diff as f64) / (expected as f64);
    let bbox = if found {
        Some((min_x, min_y, max_x, max_y))
    } else {
        None
    };
    Ok((mean_diff, bbox))
}

#[pymodule]
fn arisu_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(compute_luma_diff_fast, m)?)?;
    Ok(())
}
