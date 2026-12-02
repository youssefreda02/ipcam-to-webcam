// IPCam to Webcam - Windows 11 virtual camera ("IPCam Webcam").
//
// A Media Foundation media source that Windows' Frame Server loads for the
// virtual camera created with MFCreateVirtualCamera. Every app sees it like a
// real USB webcam, through Media Foundation and DirectShow, 32- and 64-bit.
//
// Frames come from the IPCam to Webcam app through shared memory
// "Global\IPCamWebcam_Frames_v1" (see FrameHeader below). This DLL creates
// that section (the Frame Server service may create global objects, a normal
// user program may not) with a DACL that lets the app write to it.
//
// Structure follows smourier/VCamSample (MIT), rewritten in plain COM so it
// builds with llvm-mingw.
#define WIN32_LEAN_AND_MEAN
#define WINVER 0x0A00
#define _WIN32_WINNT 0x0A00
#include <windows.h>
#include <sddl.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mferror.h>
#include <mfobjects.h>
#include <stdint.h>
#include <string.h>
#include <wchar.h>
#include <new>

// ---------------------------------------------------------------- ids
// {E57C0C87-DC92-4101-8E6E-080E7CC0E0E6}
static const GUID CLSID_IPCamVCam = {0xe57c0c87, 0xdc92, 0x4101, {0x8e, 0x6e, 0x08, 0x0e, 0x7c, 0xc0, 0xe0, 0xe6}};
static const wchar_t* CLSID_IPCamVCam_Str = L"{E57C0C87-DC92-4101-8E6E-080E7CC0E0E6}";

// values from the Windows SDK (via microsoft/windows-rs metadata)
static const GUID G_MF_DEVICESTREAM_STREAM_CATEGORY = {0x2939e7b8, 0xa62e, 0x4579, {0xb6, 0x74, 0xd4, 0x07, 0x3d, 0xfa, 0xbb, 0xba}};
static const GUID G_MF_DEVICESTREAM_STREAM_ID = {0x11bd5120, 0xd124, 0x446b, {0x88, 0xe6, 0x17, 0x06, 0x02, 0x57, 0xff, 0xf9}};
static const GUID G_MF_DEVICESTREAM_FRAMESERVER_SHARED = {0x1cb378e9, 0xb279, 0x41d4, {0xaf, 0x97, 0x34, 0xa2, 0x43, 0xe6, 0x83, 0x20}};
static const GUID G_MF_DEVICESTREAM_ATTRIBUTE_FRAMESOURCE_TYPES = {0x17145fd1, 0x1b2b, 0x423c, {0x80, 0x01, 0x2b, 0x68, 0x33, 0xed, 0x35, 0x88}};
static const GUID G_MF_VIRTUALCAMERA_PROVIDE_ASSOCIATED_CAMERA_SOURCES = {0xf0273718, 0x4a4d, 0x4ac5, {0xa1, 0x5d, 0x30, 0x5e, 0xb5, 0xe9, 0x06, 0x67}};
static const GUID G_MFT_TRANSFORM_CLSID_Attribute = {0x6821c42b, 0x65a4, 0x4e82, {0x99, 0xbc, 0x9a, 0x88, 0x20, 0x5e, 0xcd, 0x0c}};
static const GUID G_PINNAME_VIDEO_CAPTURE = {0xfb6c4281, 0x0353, 0x11d1, {0x90, 0x5f, 0x00, 0x00, 0xc0, 0xcc, 0x16, 0xba}};
static const GUID G_MFSampleExtension_Token = {0x8294da66, 0xf328, 0x4805, {0xb5, 0x51, 0x00, 0xde, 0xb4, 0xc5, 0x7a, 0x61}};
static const GUID G_MFVideoFormat_RGB32 = {0x00000016, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71}};
static const GUID G_MFVideoFormat_NV12 = {0x3231564e, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71}};

static const IID IID_IKsControl_ = {0x28f54685, 0x06fd, 0x11d2, {0xb2, 0x7a, 0x00, 0xa0, 0xc9, 0x22, 0x31, 0x96}};
static const IID IID_IMFSampleAllocatorControl_ = {0xda62b958, 0x3a38, 0x4a97, {0xbd, 0x27, 0x14, 0x9c, 0x64, 0x0c, 0x07, 0x71}};
static const IID IID_IMFMediaStream2_ = {0xc5bc37d6, 0x75c7, 0x46a1, {0xa1, 0x32, 0x81, 0xb5, 0xf7, 0x23, 0xc2, 0x0f}};
static const IID IID_IMFVirtualCamera_ = {0x1c08a864, 0xef6c, 0x4c75, {0xaf, 0x59, 0x5f, 0x2d, 0x68, 0xda, 0x95, 0x63}};

// interfaces missing from the mingw headers
struct IKsControl_ : public IUnknown {
    virtual HRESULT STDMETHODCALLTYPE KsProperty(void* Property, ULONG PropertyLength, LPVOID PropertyData, ULONG DataLength, ULONG* BytesReturned) = 0;
    virtual HRESULT STDMETHODCALLTYPE KsMethod(void* Method, ULONG MethodLength, LPVOID MethodData, ULONG DataLength, ULONG* BytesReturned) = 0;
    virtual HRESULT STDMETHODCALLTYPE KsEvent(void* Event, ULONG EventLength, LPVOID EventData, ULONG DataLength, ULONG* BytesReturned) = 0;
};
enum MFSampleAllocatorUsage_ { UsesProvidedAllocator = 0, UsesCustomAllocator = 1, DoesNotAllocate = 2 };
struct IMFSampleAllocatorControl_ : public IUnknown {
    virtual HRESULT STDMETHODCALLTYPE SetDefaultAllocator(DWORD dwOutputStreamID, IUnknown* pAllocator) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetAllocatorUsage(DWORD dwOutputStreamID, DWORD* pdwInputStreamID, MFSampleAllocatorUsage_* peUsage) = 0;
};
struct IMFMediaStream2_ : public IMFMediaStream {
    virtual HRESULT STDMETHODCALLTYPE SetStreamState(MF_STREAM_STATE value) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetStreamState(MF_STREAM_STATE* value) = 0;
};
struct IMFVirtualCamera_ : public IMFAttributes {
    virtual HRESULT STDMETHODCALLTYPE AddDeviceSourceInfo(LPCWSTR) = 0;
    virtual HRESULT STDMETHODCALLTYPE AddProperty(const void*, ULONG, const BYTE*, ULONG) = 0;
    virtual HRESULT STDMETHODCALLTYPE AddRegistryEntry(LPCWSTR, LPCWSTR, DWORD, const BYTE*, ULONG) = 0;
    virtual HRESULT STDMETHODCALLTYPE Start(IMFAsyncCallback*) = 0;
    virtual HRESULT STDMETHODCALLTYPE Stop() = 0;
    virtual HRESULT STDMETHODCALLTYPE Remove() = 0;
    virtual HRESULT STDMETHODCALLTYPE GetMediaSource(IMFMediaSource**) = 0;
    virtual HRESULT STDMETHODCALLTYPE SendCameraProperty(REFGUID, ULONG, ULONG, void*, ULONG, void*, ULONG, ULONG*) = 0;
    virtual HRESULT STDMETHODCALLTYPE CreateSyncEvent(REFGUID, ULONG, ULONG, HANDLE, IUnknown**) = 0;
    virtual HRESULT STDMETHODCALLTYPE CreateSyncSemaphore(REFGUID, ULONG, ULONG, HANDLE, LONG, IUnknown**) = 0;
    virtual HRESULT STDMETHODCALLTYPE Shutdown() = 0;
};
typedef HRESULT(WINAPI* PFN_MFCreateVirtualCamera)(int type, int lifetime, int access, LPCWSTR friendlyName,
                                                   LPCWSTR sourceId, const GUID* categories, ULONG categoryCount,
                                                   IMFVirtualCamera_** virtualCamera);

// ---------------------------------------------------------------- shared frames
static const UINT32 W = 640, H = 480, FPS = 30;
static const UINT32 RGB_BYTES = W * H * 4, NV12_BYTES = W * H * 3 / 2;
static const UINT32 SLOT_BYTES = ((RGB_BYTES + NV12_BYTES) + 4095) & ~4095u;
static const UINT32 SLOTS = 3, DATA_OFFSET = 4096;
static const UINT32 MAP_BYTES = DATA_OFFSET + SLOTS * SLOT_BYTES;
static const wchar_t* MAP_NAME = L"Global\\IPCamWebcam_Frames_v1";

#pragma pack(push, 1)
struct FrameHeader {
    UINT32 magic;              // 'IPCW'
    UINT32 version;            // 1
    UINT32 width, height;      // 640, 480
    volatile UINT32 seq;       // last complete frame (0 = none yet)
    UINT32 slots;              // 3
    UINT32 slotBytes;          // bytes per slot: BGRA then NV12
    UINT32 dataOffset;         // 4096
    volatile ULONGLONG writeTick;  // GetTickCount64() when seq was written
};
#pragma pack(pop)
static const UINT32 MAGIC = 0x57435049;

static HMODULE g_module;
static volatile LONG g_locks;

class SharedFrames {
public:
    SharedFrames() : _map(nullptr), _hdr(nullptr), _lastTry(0) { InitializeCriticalSection(&_cs); }
    ~SharedFrames() {
        if (_hdr) UnmapViewOfFile(_hdr);
        if (_map) CloseHandle(_map);
        DeleteCriticalSection(&_cs);
    }
    // Copy the newest frame into dst. Returns false if no live frame (app not sending).
    bool Copy(const GUID& fmt, BYTE* scan0, LONG pitch) {
        EnterCriticalSection(&_cs);
        Ensure();
        bool ok = false;
        if (_hdr && _hdr->magic == MAGIC && _hdr->seq != 0 && GetTickCount64() - _hdr->writeTick < 2000) {
            UINT32 seq = _hdr->seq;
            const BYTE* slot = (const BYTE*)_hdr + DATA_OFFSET + (seq % SLOTS) * SLOT_BYTES;
            if (fmt == G_MFVideoFormat_NV12) {
                const BYTE* src = slot + RGB_BYTES;
                for (UINT32 y = 0; y < H; y++) memcpy(scan0 + (LONG)y * pitch, src + y * W, W);
                for (UINT32 y = 0; y < H / 2; y++) memcpy(scan0 + (LONG)(H + y) * pitch, src + W * H + y * W, W);
            } else {
                for (UINT32 y = 0; y < H; y++) memcpy(scan0 + (LONG)y * pitch, slot + y * W * 4, W * 4);
            }
            ok = true;
        }
        LeaveCriticalSection(&_cs);
        return ok;
    }

private:
    void Ensure() {
        if (_hdr) return;
        ULONGLONG now = GetTickCount64();
        if (now - _lastTry < 500) return;
        _lastTry = now;
        // everyone may read/write; low mandatory label so the (medium) app can write
        SECURITY_ATTRIBUTES sa = {sizeof(sa), nullptr, FALSE};
        PSECURITY_DESCRIPTOR sd = nullptr;
        if (ConvertStringSecurityDescriptorToSecurityDescriptorW(
                L"D:(A;;GA;;;WD)(A;;GA;;;SY)(A;;GA;;;LS)(A;;GA;;;BA)S:(ML;;NW;;;LW)", SDDL_REVISION_1, &sd, nullptr))
            sa.lpSecurityDescriptor = sd;
        HANDLE h = CreateFileMappingW(INVALID_HANDLE_VALUE, sd ? &sa : nullptr, PAGE_READWRITE, 0, MAP_BYTES, MAP_NAME);
        bool created = h && GetLastError() != ERROR_ALREADY_EXISTS;
        if (!h) h = OpenFileMappingW(FILE_MAP_READ | FILE_MAP_WRITE, FALSE, MAP_NAME);
        if (!h) h = OpenFileMappingW(FILE_MAP_READ, FALSE, MAP_NAME);
        if (sd) LocalFree(sd);
        if (!h) return;
        void* p = MapViewOfFile(h, FILE_MAP_READ | FILE_MAP_WRITE, 0, 0, MAP_BYTES);
        if (!p) p = MapViewOfFile(h, FILE_MAP_READ, 0, 0, MAP_BYTES);
        if (!p) { CloseHandle(h); return; }
        _map = h;
        _hdr = (FrameHeader*)p;
        if (created) {
            _hdr->version = 1; _hdr->width = W; _hdr->height = H; _hdr->slots = SLOTS;
            _hdr->slotBytes = SLOT_BYTES; _hdr->dataOffset = DATA_OFFSET; _hdr->seq = 0; _hdr->writeTick = 0;
            MemoryBarrier();
            _hdr->magic = MAGIC;
        }
    }
    CRITICAL_SECTION _cs;
    HANDLE _map;
    FrameHeader* _hdr;
    ULONGLONG _lastTry;
};

// "waiting for the app" picture: warm dark grey with a lighter band
static void FillWaiting(const GUID& fmt, BYTE* scan0, LONG pitch, UINT32 frame) {
    UINT32 band = (frame * 4) % W;
    if (fmt == G_MFVideoFormat_NV12) {
        for (UINT32 y = 0; y < H; y++) {
            BYTE* row = scan0 + (LONG)y * pitch;
            memset(row, 48, W);
            for (UINT32 x = band; x < band + 24 && x < W; x++) row[x] = 90;
        }
        for (UINT32 y = 0; y < H / 2; y++) memset(scan0 + (LONG)(H + y) * pitch, 128, W);
    } else {
        for (UINT32 y = 0; y < H; y++) {
            UINT32* row = (UINT32*)(scan0 + (LONG)y * pitch);
            for (UINT32 x = 0; x < W; x++) row[x] = (x >= band && x < band + 24) ? 0xFF5A5650 : 0xFF2E2A26;
        }
    }
}

// ---------------------------------------------------------------- IMFAttributes delegation
#define ATTR_DELEGATE(attr)                                                                                          \
    STDMETHODIMP GetItem(REFGUID k, PROPVARIANT* v) override { return attr->GetItem(k, v); }                         \
    STDMETHODIMP GetItemType(REFGUID k, MF_ATTRIBUTE_TYPE* t) override { return attr->GetItemType(k, t); }           \
    STDMETHODIMP CompareItem(REFGUID k, REFPROPVARIANT v, WINBOOL* r) override { return attr->CompareItem(k, v, r); } \
    STDMETHODIMP Compare(IMFAttributes* t, MF_ATTRIBUTES_MATCH_TYPE m, WINBOOL* r) override { return attr->Compare(t, m, r); } \
    STDMETHODIMP GetUINT32(REFGUID k, UINT32* v) override { return attr->GetUINT32(k, v); }                          \
    STDMETHODIMP GetUINT64(REFGUID k, UINT64* v) override { return attr->GetUINT64(k, v); }                          \
    STDMETHODIMP GetDouble(REFGUID k, double* v) override { return attr->GetDouble(k, v); }                          \
    STDMETHODIMP GetGUID(REFGUID k, GUID* v) override { return attr->GetGUID(k, v); }                                \
    STDMETHODIMP GetStringLength(REFGUID k, UINT32* l) override { return attr->GetStringLength(k, l); }              \
    STDMETHODIMP GetString(REFGUID k, LPWSTR s, UINT32 n, UINT32* l) override { return attr->GetString(k, s, n, l); } \
    STDMETHODIMP GetAllocatedString(REFGUID k, LPWSTR* s, UINT32* l) override { return attr->GetAllocatedString(k, s, l); } \
    STDMETHODIMP GetBlobSize(REFGUID k, UINT32* n) override { return attr->GetBlobSize(k, n); }                      \
    STDMETHODIMP GetBlob(REFGUID k, UINT8* b, UINT32 n, UINT32* s) override { return attr->GetBlob(k, b, n, s); }     \
    STDMETHODIMP GetAllocatedBlob(REFGUID k, UINT8** b, UINT32* n) override { return attr->GetAllocatedBlob(k, b, n); } \
    STDMETHODIMP GetUnknown(REFGUID k, REFIID i, LPVOID* p) override { return attr->GetUnknown(k, i, p); }            \
    STDMETHODIMP SetItem(REFGUID k, REFPROPVARIANT v) override { return attr->SetItem(k, v); }                       \
    STDMETHODIMP DeleteItem(REFGUID k) override { return attr->DeleteItem(k); }                                      \
    STDMETHODIMP DeleteAllItems() override { return attr->DeleteAllItems(); }                                        \
    STDMETHODIMP SetUINT32(REFGUID k, UINT32 v) override { return attr->SetUINT32(k, v); }                           \
    STDMETHODIMP SetUINT64(REFGUID k, UINT64 v) override { return attr->SetUINT64(k, v); }                           \
    STDMETHODIMP SetDouble(REFGUID k, double v) override { return attr->SetDouble(k, v); }                           \
    STDMETHODIMP SetGUID(REFGUID k, REFGUID v) override { return attr->SetGUID(k, v); }                              \
    STDMETHODIMP SetString(REFGUID k, LPCWSTR v) override { return attr->SetString(k, v); }                          \
    STDMETHODIMP SetBlob(REFGUID k, const UINT8* b, UINT32 n) override { return attr->SetBlob(k, b, n); }             \
    STDMETHODIMP SetUnknown(REFGUID k, IUnknown* u) override { return attr->SetUnknown(k, u); }                      \
    STDMETHODIMP LockStore() override { return attr->LockStore(); }                                                  \
    STDMETHODIMP UnlockStore() override { return attr->UnlockStore(); }                                              \
    STDMETHODIMP GetCount(UINT32* n) override { return attr->GetCount(n); }                                          \
    STDMETHODIMP GetItemByIndex(UINT32 i, GUID* k, PROPVARIANT* v) override { return attr->GetItemByIndex(i, k, v); } \
    STDMETHODIMP CopyAllItems(IMFAttributes* d) override { return attr->CopyAllItems(d); }

#define REFCOUNT_IMPL                                                                \
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&_ref); } \
    STDMETHODIMP_(ULONG) Release() override {                                      \
        LONG r = InterlockedDecrement(&_ref);                                      \
        if (r == 0) delete this;                                                   \
        return r;                                                                  \
    }

template <class T> static void SafeRelease(T*& p) { if (p) { p->Release(); p = nullptr; } }

struct Lock {
    CRITICAL_SECTION* cs;
    explicit Lock(CRITICAL_SECTION* c) : cs(c) { EnterCriticalSection(cs); }
    ~Lock() { LeaveCriticalSection(cs); }
};

static HRESULT PropTime(PROPVARIANT* pv) {
    PropVariantInit(pv);
    pv->vt = VT_I8;
    pv->hVal.QuadPart = MFGetSystemTime();
    return S_OK;
}

// ---------------------------------------------------------------- stream
class MediaStream : public IMFMediaStream2_, public IKsControl_, public IMFAttributes {
public:
    MediaStream() : _ref(1), _attrs(nullptr), _queue(nullptr), _source(nullptr), _desc(nullptr), _alloc(nullptr),
                    _state(MF_STREAM_STATE_STOPPED), _format(G_MFVideoFormat_RGB32), _frame(0) {
        InitializeCriticalSection(&_cs);
        InterlockedIncrement(&g_locks);
    }
    ~MediaStream() {
        Shutdown();
        SafeRelease(_attrs);
        DeleteCriticalSection(&_cs);
        InterlockedDecrement(&g_locks);
    }

    HRESULT Initialize(IMFMediaSource* source) {
        HRESULT hr = MFCreateAttributes(&_attrs, 8);
        if (FAILED(hr)) return hr;
        _source = source;  // weak: the source owns the stream
        _attrs->SetGUID(G_MF_DEVICESTREAM_STREAM_CATEGORY, G_PINNAME_VIDEO_CAPTURE);
        _attrs->SetUINT32(G_MF_DEVICESTREAM_STREAM_ID, 0);
        _attrs->SetUINT32(G_MF_DEVICESTREAM_FRAMESERVER_SHARED, 1);
        _attrs->SetUINT32(G_MF_DEVICESTREAM_ATTRIBUTE_FRAMESOURCE_TYPES, 1 /* MFFrameSourceTypes_Color */);
        hr = MFCreateEventQueue(&_queue);
        if (FAILED(hr)) return hr;

        IMFMediaType* types[2] = {nullptr, nullptr};
        const GUID subtypes[2] = {G_MFVideoFormat_RGB32, G_MFVideoFormat_NV12};
        for (int i = 0; i < 2; i++) {
            hr = MFCreateMediaType(&types[i]);
            if (FAILED(hr)) return hr;
            types[i]->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
            types[i]->SetGUID(MF_MT_SUBTYPE, subtypes[i]);
            MFSetAttributeSize(types[i], MF_MT_FRAME_SIZE, W, H);
            types[i]->SetUINT32(MF_MT_DEFAULT_STRIDE, i == 0 ? W * 4 : W);
            types[i]->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
            types[i]->SetUINT32(MF_MT_ALL_SAMPLES_INDEPENDENT, TRUE);
            MFSetAttributeRatio(types[i], MF_MT_FRAME_RATE, FPS, 1);
            types[i]->SetUINT32(MF_MT_AVG_BITRATE, (i == 0 ? RGB_BYTES : NV12_BYTES) * 8 * FPS);
            MFSetAttributeRatio(types[i], MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
        }
        hr = MFCreateStreamDescriptor(0, 2, types, &_desc);
        if (SUCCEEDED(hr)) {
            IMFMediaTypeHandler* handler = nullptr;
            if (SUCCEEDED(_desc->GetMediaTypeHandler(&handler))) {
                handler->SetCurrentMediaType(types[0]);
                handler->Release();
            }
        }
        types[0]->Release();
        types[1]->Release();
        return hr;
    }

    HRESULT Start(IMFMediaType* type) {
        Lock l(&_cs);
        if (!_queue) return MF_E_SHUTDOWN;
        if (type) type->GetGUID(MF_MT_SUBTYPE, &_format);
        if (_alloc && type) _alloc->InitializeSampleAllocator(10, type);
        _state = MF_STREAM_STATE_RUNNING;
        return _queue->QueueEventParamVar(MEStreamStarted, GUID_NULL, S_OK, nullptr);
    }
    HRESULT Stop() {
        Lock l(&_cs);
        if (!_queue) return MF_E_SHUTDOWN;
        if (_alloc) _alloc->UninitializeSampleAllocator();
        _state = MF_STREAM_STATE_STOPPED;
        return _queue->QueueEventParamVar(MEStreamStopped, GUID_NULL, S_OK, nullptr);
    }
    void Shutdown() {
        Lock l(&_cs);
        if (_queue) { _queue->Shutdown(); SafeRelease(_queue); }
        SafeRelease(_desc);
        SafeRelease(_alloc);
        _source = nullptr;
    }
    HRESULT SetAllocator(IUnknown* a) {
        Lock l(&_cs);
        SafeRelease(_alloc);
        return a ? a->QueryInterface(IID_IMFVideoSampleAllocatorEx, (void**)&_alloc) : E_POINTER;
    }

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IMFMediaEventGenerator || riid == IID_IMFMediaStream || riid == IID_IMFMediaStream2_)
            *ppv = static_cast<IMFMediaStream2_*>(this);
        else if (riid == IID_IKsControl_) *ppv = static_cast<IKsControl_*>(this);
        else if (riid == IID_IMFAttributes) *ppv = static_cast<IMFAttributes*>(this);
        else { *ppv = nullptr; return E_NOINTERFACE; }
        AddRef();
        return S_OK;
    }
    REFCOUNT_IMPL
    ATTR_DELEGATE(_attrs)

    // IMFMediaEventGenerator
    STDMETHODIMP BeginGetEvent(IMFAsyncCallback* cb, IUnknown* st) override {
        Lock l(&_cs);
        return _queue ? _queue->BeginGetEvent(cb, st) : MF_E_SHUTDOWN;
    }
    STDMETHODIMP EndGetEvent(IMFAsyncResult* r, IMFMediaEvent** e) override {
        Lock l(&_cs);
        return _queue ? _queue->EndGetEvent(r, e) : MF_E_SHUTDOWN;
    }
    STDMETHODIMP GetEvent(DWORD f, IMFMediaEvent** e) override {
        IMFMediaEventQueue* q;
        { Lock l(&_cs); q = _queue; if (q) q->AddRef(); }
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->GetEvent(f, e);
        q->Release();
        return hr;
    }
    STDMETHODIMP QueueEvent(MediaEventType met, REFGUID ext, HRESULT st, const PROPVARIANT* v) override {
        Lock l(&_cs);
        return _queue ? _queue->QueueEventParamVar(met, ext, st, v) : MF_E_SHUTDOWN;
    }
    // IMFMediaStream
    STDMETHODIMP GetMediaSource(IMFMediaSource** s) override {
        if (!s) return E_POINTER;
        Lock l(&_cs);
        if (!_source) return MF_E_SHUTDOWN;
        *s = _source;
        _source->AddRef();
        return S_OK;
    }
    STDMETHODIMP GetStreamDescriptor(IMFStreamDescriptor** d) override {
        if (!d) return E_POINTER;
        Lock l(&_cs);
        if (!_desc) return MF_E_SHUTDOWN;
        *d = _desc;
        _desc->AddRef();
        return S_OK;
    }
    STDMETHODIMP RequestSample(IUnknown* token) override {
        Lock l(&_cs);
        if (!_queue) return MF_E_SHUTDOWN;
        IMFSample* sample = nullptr;
        HRESULT hr = E_FAIL;
        if (_alloc) hr = _alloc->AllocateSample(&sample);
        if (FAILED(hr)) {  // no allocator from the frame server: make our own
            IMFMediaBuffer* mb = nullptr;
            hr = MFCreateSample(&sample);
            if (SUCCEEDED(hr)) hr = MFCreateMemoryBuffer(_format == G_MFVideoFormat_NV12 ? NV12_BYTES : RGB_BYTES, &mb);
            if (SUCCEEDED(hr)) hr = sample->AddBuffer(mb);
            SafeRelease(mb);
            if (FAILED(hr)) { SafeRelease(sample); return hr; }
        }
        Fill(sample);
        sample->SetSampleTime(MFGetSystemTime());
        sample->SetSampleDuration(10000000 / FPS);
        if (token) sample->SetUnknown(G_MFSampleExtension_Token, token);
        hr = _queue->QueueEventParamUnk(MEMediaSample, GUID_NULL, S_OK, sample);
        sample->Release();
        return hr;
    }
    // IMFMediaStream2
    STDMETHODIMP SetStreamState(MF_STREAM_STATE value) override {
        if (_state == value) return S_OK;
        switch (value) {
            case MF_STREAM_STATE_PAUSED: _state = value; return S_OK;
            case MF_STREAM_STATE_RUNNING: return Start(nullptr);
            case MF_STREAM_STATE_STOPPED: return Stop();
            default: return MF_E_INVALID_STATE_TRANSITION;
        }
    }
    STDMETHODIMP GetStreamState(MF_STREAM_STATE* v) override {
        if (!v) return E_POINTER;
        *v = _state;
        return S_OK;
    }
    // IKsControl: no camera properties
    STDMETHODIMP KsProperty(void*, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }
    STDMETHODIMP KsMethod(void*, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }
    STDMETHODIMP KsEvent(void*, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }

private:
    void Fill(IMFSample* sample) {
        IMFMediaBuffer* mb = nullptr;
        if (FAILED(sample->GetBufferByIndex(0, &mb))) return;
        _frame++;
        IMF2DBuffer2* b2 = nullptr;
        if (SUCCEEDED(mb->QueryInterface(IID_IMF2DBuffer2, (void**)&b2))) {
            BYTE *scan0 = nullptr, *start = nullptr;
            LONG pitch = 0;
            DWORD len = 0;
            if (SUCCEEDED(b2->Lock2DSize(MF2DBuffer_LockFlags_Write, &scan0, &pitch, &start, &len))) {
                if (!_frames.Copy(_format, scan0, pitch)) FillWaiting(_format, scan0, pitch, _frame);
                b2->Unlock2D();
            }
            b2->Release();
        } else {
            BYTE* p = nullptr;
            DWORD maxLen = 0, cur = 0;
            if (SUCCEEDED(mb->Lock(&p, &maxLen, &cur))) {
                bool nv12 = _format == G_MFVideoFormat_NV12;
                LONG pitch = nv12 ? W : W * 4;
                if (!_frames.Copy(_format, p, pitch)) FillWaiting(_format, p, pitch, _frame);
                mb->Unlock();
                mb->SetCurrentLength(nv12 ? NV12_BYTES : RGB_BYTES);
            }
        }
        mb->Release();
    }

    LONG _ref;
    CRITICAL_SECTION _cs;
    IMFAttributes* _attrs;
    IMFMediaEventQueue* _queue;
    IMFMediaSource* _source;
    IMFStreamDescriptor* _desc;
    IMFVideoSampleAllocatorEx* _alloc;
    MF_STREAM_STATE _state;
    GUID _format;
    UINT32 _frame;
    SharedFrames _frames;
};

// ---------------------------------------------------------------- source
class MediaSource : public IMFMediaSourceEx, public IMFGetService, public IKsControl_,
                    public IMFSampleAllocatorControl_, public IMFAttributes {
public:
    MediaSource() : _ref(1), _attrs(nullptr), _queue(nullptr), _desc(nullptr), _stream(nullptr) {
        InitializeCriticalSection(&_cs);
        InterlockedIncrement(&g_locks);
    }
    ~MediaSource() {
        Shutdown();
        SafeRelease(_attrs);
        DeleteCriticalSection(&_cs);
        InterlockedDecrement(&g_locks);
    }
    HRESULT Initialize(IMFAttributes* from) {
        HRESULT hr = MFCreateAttributes(&_attrs, 8);
        if (FAILED(hr)) return hr;
        if (from) from->CopyAllItems(_attrs);
        _stream = new (std::nothrow) MediaStream();
        if (!_stream) return E_OUTOFMEMORY;
        hr = _stream->Initialize(this);
        if (FAILED(hr)) return hr;
        IMFStreamDescriptor* sd = nullptr;
        hr = _stream->GetStreamDescriptor(&sd);
        if (FAILED(hr)) return hr;
        hr = MFCreatePresentationDescriptor(1, &sd, &_desc);
        sd->Release();
        if (FAILED(hr)) return hr;
        return MFCreateEventQueue(&_queue);
    }

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IMFMediaEventGenerator || riid == IID_IMFMediaSource || riid == IID_IMFMediaSourceEx)
            *ppv = static_cast<IMFMediaSourceEx*>(this);
        else if (riid == IID_IMFGetService) *ppv = static_cast<IMFGetService*>(this);
        else if (riid == IID_IKsControl_) *ppv = static_cast<IKsControl_*>(this);
        else if (riid == IID_IMFSampleAllocatorControl_) *ppv = static_cast<IMFSampleAllocatorControl_*>(this);
        else if (riid == IID_IMFAttributes) *ppv = static_cast<IMFAttributes*>(this);
        else { *ppv = nullptr; return E_NOINTERFACE; }
        AddRef();
        return S_OK;
    }
    REFCOUNT_IMPL
    ATTR_DELEGATE(_attrs)

    // IMFMediaEventGenerator
    STDMETHODIMP BeginGetEvent(IMFAsyncCallback* cb, IUnknown* st) override {
        Lock l(&_cs);
        return _queue ? _queue->BeginGetEvent(cb, st) : MF_E_SHUTDOWN;
    }
    STDMETHODIMP EndGetEvent(IMFAsyncResult* r, IMFMediaEvent** e) override {
        Lock l(&_cs);
        return _queue ? _queue->EndGetEvent(r, e) : MF_E_SHUTDOWN;
    }
    STDMETHODIMP GetEvent(DWORD f, IMFMediaEvent** e) override {
        IMFMediaEventQueue* q;
        { Lock l(&_cs); q = _queue; if (q) q->AddRef(); }
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->GetEvent(f, e);
        q->Release();
        return hr;
    }
    STDMETHODIMP QueueEvent(MediaEventType met, REFGUID ext, HRESULT st, const PROPVARIANT* v) override {
        Lock l(&_cs);
        return _queue ? _queue->QueueEventParamVar(met, ext, st, v) : MF_E_SHUTDOWN;
    }
    // IMFMediaSource
    STDMETHODIMP GetCharacteristics(DWORD* c) override {
        if (!c) return E_POINTER;
        *c = MFMEDIASOURCE_IS_LIVE;
        return S_OK;
    }
    STDMETHODIMP CreatePresentationDescriptor(IMFPresentationDescriptor** pd) override {
        if (!pd) return E_POINTER;
        Lock l(&_cs);
        return _desc ? _desc->Clone(pd) : MF_E_SHUTDOWN;
    }
    STDMETHODIMP Start(IMFPresentationDescriptor* pd, const GUID* fmt, const PROPVARIANT* pos) override {
        if (!pd || !pos) return E_POINTER;
        if (fmt && *fmt != GUID_NULL) return MF_E_UNSUPPORTED_TIME_FORMAT;
        Lock l(&_cs);
        if (!_queue || !_desc) return MF_E_SHUTDOWN;
        DWORD count = 0;
        HRESULT hr = pd->GetStreamDescriptorCount(&count);
        if (FAILED(hr) || count != 1) return E_INVALIDARG;
        BOOL selected = FALSE;
        IMFStreamDescriptor* sd = nullptr;
        hr = pd->GetStreamDescriptorByIndex(0, &selected, &sd);
        if (FAILED(hr)) return hr;
        MF_STREAM_STATE state;
        _stream->GetStreamState(&state);
        if (selected) {
            _desc->SelectStream(0);
            if (state == MF_STREAM_STATE_STOPPED) {
                _queue->QueueEventParamUnk(MENewStream, GUID_NULL, S_OK, static_cast<IMFMediaStream2_*>(_stream));
                IMFMediaTypeHandler* h = nullptr;
                IMFMediaType* t = nullptr;
                if (SUCCEEDED(sd->GetMediaTypeHandler(&h)) && SUCCEEDED(h->GetCurrentMediaType(&t))) {
                    hr = _stream->Start(t);
                    t->Release();
                } else {
                    hr = _stream->Start(nullptr);
                }
                SafeRelease(h);
            }
        } else if (state != MF_STREAM_STATE_STOPPED) {
            _desc->DeselectStream(0);
            _stream->Stop();
        }
        sd->Release();
        PROPVARIANT time;
        PropTime(&time);
        return _queue->QueueEventParamVar(MESourceStarted, GUID_NULL, S_OK, &time);
    }
    STDMETHODIMP Stop() override {
        Lock l(&_cs);
        if (!_queue || !_desc) return MF_E_SHUTDOWN;
        _stream->Stop();
        _desc->DeselectStream(0);
        PROPVARIANT time;
        PropTime(&time);
        return _queue->QueueEventParamVar(MESourceStopped, GUID_NULL, S_OK, &time);
    }
    STDMETHODIMP Pause() override { return MF_E_INVALID_STATE_TRANSITION; }
    STDMETHODIMP Shutdown() override {
        Lock l(&_cs);
        if (!_queue) return MF_E_SHUTDOWN;
        _queue->Shutdown();
        SafeRelease(_queue);
        if (_stream) { _stream->Shutdown(); _stream->Release(); _stream = nullptr; }
        SafeRelease(_desc);
        return S_OK;
    }
    // IMFMediaSourceEx
    STDMETHODIMP GetSourceAttributes(IMFAttributes** a) override {
        if (!a) return E_POINTER;
        return QueryInterface(IID_IMFAttributes, (void**)a);
    }
    STDMETHODIMP GetStreamAttributes(DWORD id, IMFAttributes** a) override {
        if (!a) return E_POINTER;
        Lock l(&_cs);
        if (id != 0 || !_stream) return E_FAIL;
        return _stream->QueryInterface(IID_IMFAttributes, (void**)a);
    }
    STDMETHODIMP SetD3DManager(IUnknown*) override { return S_OK; }  // CPU samples only
    // IMFGetService
    STDMETHODIMP GetService(REFGUID, REFIID, LPVOID* p) override {
        if (p) *p = nullptr;
        return MF_E_UNSUPPORTED_SERVICE;
    }
    // IMFSampleAllocatorControl
    STDMETHODIMP SetDefaultAllocator(DWORD id, IUnknown* a) override {
        Lock l(&_cs);
        if (id != 0 || !_stream) return E_FAIL;
        return _stream->SetAllocator(a);
    }
    STDMETHODIMP GetAllocatorUsage(DWORD id, DWORD* in, MFSampleAllocatorUsage_* u) override {
        if (!in || !u) return E_POINTER;
        if (id != 0) return E_FAIL;
        *in = id;
        *u = UsesProvidedAllocator;
        return S_OK;
    }
    // IKsControl
    STDMETHODIMP KsProperty(void*, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }
    STDMETHODIMP KsMethod(void*, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }
    STDMETHODIMP KsEvent(void*, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }

private:
    LONG _ref;
    CRITICAL_SECTION _cs;
    IMFAttributes* _attrs;
    IMFMediaEventQueue* _queue;
    IMFPresentationDescriptor* _desc;
    MediaStream* _stream;
};

// ---------------------------------------------------------------- activator (what the frame server creates)
class Activator : public IMFActivate {
public:
    Activator() : _ref(1), _attrs(nullptr), _source(nullptr) { InterlockedIncrement(&g_locks); }
    ~Activator() {
        SafeRelease(_source);
        SafeRelease(_attrs);
        InterlockedDecrement(&g_locks);
    }
    HRESULT Initialize() {
        HRESULT hr = MFCreateAttributes(&_attrs, 4);
        if (FAILED(hr)) return hr;
        _attrs->SetUINT32(G_MF_VIRTUALCAMERA_PROVIDE_ASSOCIATED_CAMERA_SOURCES, 1);
        _attrs->SetGUID(G_MFT_TRANSFORM_CLSID_Attribute, CLSID_IPCamVCam);
        _source = new (std::nothrow) MediaSource();
        if (!_source) return E_OUTOFMEMORY;
        return _source->Initialize(_attrs);
    }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IMFAttributes || riid == IID_IMFActivate) *ppv = static_cast<IMFActivate*>(this);
        else { *ppv = nullptr; return E_NOINTERFACE; }
        AddRef();
        return S_OK;
    }
    REFCOUNT_IMPL
    ATTR_DELEGATE(_attrs)
    STDMETHODIMP ActivateObject(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (!_source) return MF_E_SHUTDOWN;
        return _source->QueryInterface(riid, ppv);
    }
    STDMETHODIMP ShutdownObject() override { return S_OK; }
    STDMETHODIMP DetachObject() override {
        SafeRelease(_source);
        return S_OK;
    }

private:
    LONG _ref;
    IMFAttributes* _attrs;
    MediaSource* _source;
};

class ClassFactory : public IClassFactory {
public:
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IClassFactory) { *ppv = this; AddRef(); return S_OK; }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { InterlockedIncrement(&g_locks); return 2; }
    STDMETHODIMP_(ULONG) Release() override { InterlockedDecrement(&g_locks); return 1; }
    STDMETHODIMP CreateInstance(IUnknown* outer, REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (outer) return CLASS_E_NOAGGREGATION;
        Activator* a = new (std::nothrow) Activator();
        if (!a) return E_OUTOFMEMORY;
        HRESULT hr = a->Initialize();
        if (SUCCEEDED(hr)) hr = a->QueryInterface(riid, ppv);
        a->Release();
        return hr;
    }
    STDMETHODIMP LockServer(BOOL lock) override {
        if (lock) InterlockedIncrement(&g_locks); else InterlockedDecrement(&g_locks);
        return S_OK;
    }
};
static ClassFactory g_factory;

// ---------------------------------------------------------------- exports
extern "C" BOOL WINAPI DllMain(HINSTANCE h, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_module = h;
        DisableThreadLibraryCalls(h);
    }
    return TRUE;
}

extern "C" HRESULT WINAPI DllCanUnloadNow() { return g_locks == 0 ? S_OK : S_FALSE; }

extern "C" HRESULT WINAPI DllGetClassObject(REFCLSID clsid, REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    *ppv = nullptr;
    if (clsid != CLSID_IPCamVCam) return CLASS_E_CLASSNOTAVAILABLE;
    return g_factory.QueryInterface(riid, ppv);
}

// a virtual camera source must be registered in HKLM (the frame server loads it)
extern "C" HRESULT WINAPI DllRegisterServer() {
    wchar_t path[MAX_PATH];
    if (!GetModuleFileNameW(g_module, path, MAX_PATH)) return HRESULT_FROM_WIN32(GetLastError());
    wchar_t key[128];
    swprintf(key, 128, L"Software\\Classes\\CLSID\\%ls\\InprocServer32", CLSID_IPCamVCam_Str);
    HKEY k;
    LONG r = RegCreateKeyExW(HKEY_LOCAL_MACHINE, key, 0, nullptr, 0, KEY_WRITE, nullptr, &k, nullptr);
    if (r) return HRESULT_FROM_WIN32(r);
    r = RegSetValueExW(k, nullptr, 0, REG_SZ, (const BYTE*)path, (DWORD)((wcslen(path) + 1) * sizeof(wchar_t)));
    const wchar_t* tm = L"Both";
    if (!r) r = RegSetValueExW(k, L"ThreadingModel", 0, REG_SZ, (const BYTE*)tm, (DWORD)((wcslen(tm) + 1) * sizeof(wchar_t)));
    RegCloseKey(k);
    return HRESULT_FROM_WIN32(r);
}

extern "C" HRESULT WINAPI DllUnregisterServer() {
    wchar_t key[128];
    swprintf(key, 128, L"Software\\Classes\\CLSID\\%ls", CLSID_IPCamVCam_Str);
    LONG r = RegDeleteTreeW(HKEY_LOCAL_MACHINE, key);
    return (r == ERROR_SUCCESS || r == ERROR_FILE_NOT_FOUND) ? S_OK : HRESULT_FROM_WIN32(r);
}

// Create (or remove) the virtual camera itself.
//   system = 1: survives reboots, for all users (needs admin)
//   system = 0: lives while the calling process keeps it (kept in g_session)
static IMFVirtualCamera_* g_session = nullptr;

static HRESULT MakeVCam(int system, LPCWSTR name, IMFVirtualCamera_** out) {
    HMODULE m = LoadLibraryW(L"mfsensorgroup.dll");
    if (!m) return HRESULT_FROM_WIN32(GetLastError());
    PFN_MFCreateVirtualCamera create = (PFN_MFCreateVirtualCamera)GetProcAddress(m, "MFCreateVirtualCamera");
    if (!create) return E_NOTIMPL;  // Windows 10: no virtual camera API
    return create(0 /* SoftwareCameraSource */, system ? 1 : 0, system ? 1 : 0,
                  name && *name ? name : L"IPCam Webcam", CLSID_IPCamVCam_Str, nullptr, 0, out);
}

extern "C" HRESULT WINAPI VCamCreate(int system, LPCWSTR name) {
    CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    MFStartup(MF_VERSION, MFSTARTUP_FULL);
    IMFVirtualCamera_* vc = nullptr;
    HRESULT hr = MakeVCam(system, name, &vc);
    if (SUCCEEDED(hr)) hr = vc->Start(nullptr);
    if (SUCCEEDED(hr) && !system) {
        SafeRelease(g_session);
        g_session = vc;  // keep it: the camera lives as long as this object
        return hr;
    }
    SafeRelease(vc);
    return hr;
}

extern "C" HRESULT WINAPI VCamRemove(int system, LPCWSTR name) {
    CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    MFStartup(MF_VERSION, MFSTARTUP_FULL);
    if (!system && g_session) {
        HRESULT hr = g_session->Remove();
        SafeRelease(g_session);
        return hr;
    }
    IMFVirtualCamera_* vc = nullptr;
    HRESULT hr = MakeVCam(system, name, &vc);
    if (SUCCEEDED(hr)) hr = vc->Remove();
    SafeRelease(vc);
    return hr;
}

// rundll32 entry points (used by the installer, which runs as admin):
//   rundll32 ipcam_vcam.dll,Install IPCam Webcam
//   rundll32 ipcam_vcam.dll,Uninstall IPCam Webcam
static void WriteResult(const wchar_t* what, HRESULT hr) {
    wchar_t path[MAX_PATH];
    if (!GetModuleFileNameW(g_module, path, MAX_PATH)) return;
    wchar_t* slash = wcsrchr(path, L'\\');
    if (!slash) return;
    wcscpy(slash + 1, L"vcam_result.txt");
    HANDLE f = CreateFileW(path, GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, 0, nullptr);
    if (f == INVALID_HANDLE_VALUE) return;
    char line[96];
    int n = wsprintfA(line, "%ls 0x%08X\r\n", what, (unsigned)hr);
    DWORD w;
    WriteFile(f, line, n, &w, nullptr);
    CloseHandle(f);
}
extern "C" void CALLBACK InstallW(HWND, HINSTANCE, LPWSTR cmd, int) { WriteResult(L"install", VCamCreate(1, cmd)); }
extern "C" void CALLBACK UninstallW(HWND, HINSTANCE, LPWSTR cmd, int) { WriteResult(L"uninstall", VCamRemove(1, cmd)); }
