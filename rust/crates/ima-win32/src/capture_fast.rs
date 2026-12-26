//! Fast native Windows GDI screen region capture (`BitBlt` + `GetDIBits`)
//! returning a contiguous top-down BGRA byte buffer (`width * height * 4` bytes).

/// Validate capture region dimensions and return expected BGRA byte length.
pub fn validate_region(width: i32, height: i32) -> Result<usize, String> {
    if width <= 0 || height <= 0 {
        return Err(format!("invalid capture dimensions: {width}x{height}"));
    }
    let pixels = (width as usize)
        .checked_mul(height as usize)
        .ok_or_else(|| format!("capture dimensions overflow: {width}x{height}"))?;
    pixels
        .checked_mul(4)
        .ok_or_else(|| format!("capture buffer size overflow: {width}x{height}"))
}

/// Capture a desktop rectangle `(left, top, width, height)` in physical virtual-screen
/// coordinates into a contiguous top-down BGRA byte buffer.
#[cfg(windows)]
pub fn capture_region_bgra(left: i32, top: i32, width: i32, height: i32) -> Result<Vec<u8>, String> {
    use core::ffi::c_void;
    use core::ptr::null_mut;
    use windows_sys::Win32::Graphics::Gdi::{
        BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC,
        GetDIBits, ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, CAPTUREBLT,
        DIB_RGB_COLORS, HBITMAP, HDC, HGDIOBJ, SRCCOPY,
    };

    let byte_len = validate_region(width, height)?;

    struct ScreenDc(HDC);
    impl Drop for ScreenDc {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    ReleaseDC(null_mut(), self.0);
                }
            }
        }
    }

    struct MemDc(HDC);
    impl Drop for MemDc {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    DeleteDC(self.0);
                }
            }
        }
    }

    struct Bitmap(HBITMAP);
    impl Drop for Bitmap {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    DeleteObject(self.0 as HGDIOBJ);
                }
            }
        }
    }

    struct SelectedObj {
        dc: HDC,
        prev: HGDIOBJ,
    }
    impl Drop for SelectedObj {
        fn drop(&mut self) {
            if !self.dc.is_null() && !self.prev.is_null() {
                unsafe {
                    SelectObject(self.dc, self.prev);
                }
            }
        }
    }

    // SAFETY: All Win32 GDI handles are checked for null/error and released via RAII guards
    // in reverse creation order (SelectedObj -> Bitmap -> MemDc -> ScreenDc).
    unsafe {
        let screen_dc = ScreenDc(GetDC(null_mut()));
        if screen_dc.0.is_null() {
            return Err("GetDC(NULL) failed".to_string());
        }

        let mem_dc = MemDc(CreateCompatibleDC(screen_dc.0));
        if mem_dc.0.is_null() {
            return Err("CreateCompatibleDC failed".to_string());
        }

        let bitmap = Bitmap(CreateCompatibleBitmap(screen_dc.0, width, height));
        if bitmap.0.is_null() {
            return Err("CreateCompatibleBitmap failed".to_string());
        }

        {
            let prev = SelectObject(mem_dc.0, bitmap.0 as HGDIOBJ);
            if prev.is_null() || prev == (-1isize as HGDIOBJ) {
                return Err("SelectObject failed".to_string());
            }
            let _selected = SelectedObj { dc: mem_dc.0, prev };

            let ok = BitBlt(
                mem_dc.0,
                0,
                0,
                width,
                height,
                screen_dc.0,
                left,
                top,
                SRCCOPY | CAPTUREBLT,
            );
            if ok == 0 {
                let retry_ok = BitBlt(
                    mem_dc.0,
                    0,
                    0,
                    width,
                    height,
                    screen_dc.0,
                    left,
                    top,
                    SRCCOPY,
                );
                if retry_ok == 0 {
                    return Err("BitBlt failed".to_string());
                }
            }
        } // Deselect bitmap before GetDIBits per MSDN requirements.

        let mut bmi: BITMAPINFO = core::mem::zeroed();
        bmi.bmiHeader.biSize = core::mem::size_of::<BITMAPINFOHEADER>() as u32;
        bmi.bmiHeader.biWidth = width;
        bmi.bmiHeader.biHeight = -height; // negative = top-down BGRA rows
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;

        let mut buf = vec![0u8; byte_len];
        let lines = GetDIBits(
            mem_dc.0,
            bitmap.0,
            0,
            height as u32,
            buf.as_mut_ptr() as *mut c_void,
            &mut bmi,
            DIB_RGB_COLORS,
        );
        if lines == 0 {
            return Err("GetDIBits failed".to_string());
        }

        Ok(buf)
    }
}

/// Non-Windows stub returning `Err("windows_only")`.
#[cfg(not(windows))]
pub fn capture_region_bgra(
    _left: i32,
    _top: i32,
    _width: i32,
    _height: i32,
) -> Result<Vec<u8>, String> {
    Err("windows_only".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_region_dimensions() {
        assert!(validate_region(0, 100).is_err());
        assert!(validate_region(100, 0).is_err());
        assert!(validate_region(-10, 10).is_err());
        assert_eq!(validate_region(64, 32).unwrap(), 64 * 32 * 4);
    }

    #[cfg(windows)]
    #[test]
    fn captures_small_desktop_region_bgra() {
        let buf = capture_region_bgra(0, 0, 32, 24).expect("GDI capture should succeed on Windows");
        assert_eq!(buf.len(), 32 * 24 * 4);
    }

    #[cfg(windows)]
    #[test]
    fn rejects_invalid_dimensions() {
        assert!(capture_region_bgra(0, 0, 0, 10).is_err());
        assert!(capture_region_bgra(0, 0, 10, -5).is_err());
    }

    #[cfg(not(windows))]
    #[test]
    fn non_windows_returns_windows_only() {
        assert_eq!(capture_region_bgra(0, 0, 16, 16), Err("windows_only".to_string()));
    }
}
