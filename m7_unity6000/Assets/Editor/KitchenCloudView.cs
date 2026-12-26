using BCIIntelligentRobot.Kitchen;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.Rendering;

public static class KitchenCloudView
{
    [MenuItem("BCI/Kitchen/Open Cloud Viewer")]
    static void Open()
    {
        if (EditorApplication.isPlayingOrWillChangePlaymode) return;
        if (Resources.Load<TextAsset>("KitchenCloudV4/scene") == null)
        {
            Debug.LogError("Missing KitchenCloudV4 resources. Run python -m scripts.pi05_v4.unity_assets first.");
            return;
        }
        if (!EditorSceneManager.SaveCurrentModifiedScenesIfUserWantsTo()) return;
        EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        var root = new GameObject("Cloud Kitchen (read only)");
        var mirror = root.AddComponent<KitchenSceneMirror>();
        mirror.resourceRoot = "KitchenCloudV4";
        root.AddComponent<KitchenPlatformView>().Mirror = mirror;
        var camera = new GameObject("Main Camera").AddComponent<Camera>();
        camera.tag = "MainCamera";
        camera.transform.position = new Vector3(0, 2.35f, -2.25f);
        camera.transform.LookAt(new Vector3(0, 1.02f, -0.1f));
        camera.fieldOfView = 44;
        camera.nearClipPlane = .02f;
        camera.clearFlags = CameraClearFlags.SolidColor;
        camera.backgroundColor = new Color(.20f, .25f, .30f);
        RenderSettings.ambientMode = AmbientMode.Flat;
        RenderSettings.ambientLight = new Color(.55f, .56f, .6f);
        var light = new GameObject("Key light").AddComponent<Light>();
        light.type = LightType.Directional;
        light.transform.rotation = Quaternion.Euler(52, -30, 0);
        light.shadows = LightShadows.Soft;
        light.intensity = 1.15f;
        Selection.activeGameObject = root;
        Debug.Log("Press Play to view the cloud kitchen on 127.0.0.1:11032.");
    }
}
